import json
import os
import sys
import tempfile
import time
from datetime import datetime, timezone

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
CACHE_FILE = "posted_promotions.json"
API_URL = (
    "https://store-site-backend-static-ipv4.ak.epicgames.com/freeGamesPromotions"
    "?locale=en-GB&country=GB&allowCountries=GB"
)

if not WEBHOOK_URL:
  print(
      "❌ ERROR: DISCORD_WEBHOOK_URL is missing or empty.",
      file=sys.stderr,
  )
  sys.exit(1)


def build_session() -> requests.Session:
  """Create a requests session with retries for transient GET failures."""
  retry = Retry(
      total=3,
      backoff_factor=1.5,
      status_forcelist=[429, 500, 502, 503, 504],
      allowed_methods=["GET"],
      raise_on_status=False,
  )
  adapter = HTTPAdapter(max_retries=retry)
  session = requests.Session()
  session.mount("https://", adapter)
  session.mount("http://", adapter)
  session.headers.update({"User-Agent": "Mozilla/5.0"})
  return session


def load_cache(cache_path: str) -> set[str]:
  """Load previously announced promotion keys from disk."""
  if not os.path.exists(cache_path):
    return set()
  try:
    with open(cache_path, "r", encoding="utf-8") as f:
      data = json.load(f)
      if isinstance(data, list):
        return {str(item) for item in data}
  except Exception as e:
    print(
        f"⚠️ Warning: Could not read cache '{cache_path}': {e}",
        file=sys.stderr,
    )
  return set()


def save_cache_atomic(cache_path: str, posted_promos: set[str]) -> None:
  """Atomically persist promotion keys using a temporary file and os.replace."""
  cache_dir = os.path.dirname(os.path.abspath(cache_path)) or "."
  os.makedirs(cache_dir, exist_ok=True)
  tmp_path = None
  try:
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=cache_dir,
        prefix=".posted_promotions_",
        suffix=".tmp",
        delete=False,
    ) as tmp_file:
      tmp_path = tmp_file.name
      json.dump(sorted(posted_promos), tmp_file, indent=2)
      tmp_file.flush()
      os.fsync(tmp_file.fileno())
    os.replace(tmp_path, cache_path)
  except Exception:
    if tmp_path and os.path.exists(tmp_path):
      try:
        os.remove(tmp_path)
      except OSError:
        pass
    raise


def format_claim_by(raw_end_date: str) -> str:
  """Format end date with DD/MM/YYYY plus Discord local (:f) and relative (:R) timestamps."""
  try:
    parsed_end = datetime.fromisoformat(raw_end_date.replace("Z", "+00:00"))
    if parsed_end.tzinfo is None:
      parsed_end = parsed_end.replace(tzinfo=timezone.utc)
    end_date_str = parsed_end.strftime("%d/%m/%Y")
    unix_ts = int(parsed_end.timestamp())
    return f"{end_date_str}\n<t:{unix_ts}:f> (<t:{unix_ts}:R>)"
  except Exception:
    parts = raw_end_date[:10].split("-")
    if len(parts) == 3:
      return f"{parts[2]}/{parts[1]}/{parts[0]}"
    return raw_end_date[:10]


def post_discord_embed(
    session: requests.Session,
    webhook_url: str,
    embed: dict,
    max_attempts: int = 4,
) -> bool:
  """Send a Discord embed, honoring 429 Retry-After headers when rate-limited."""
  for attempt in range(1, max_attempts + 1):
    try:
      resp = session.post(
          webhook_url,
          json={"embeds": [embed]},
          timeout=10,
      )
    except Exception as e:
      if attempt == max_attempts:
        print(
            f"❌ Webhook request failed after {max_attempts} attempts: {e}",
            file=sys.stderr,
        )
        return False
      sleep_for = min(2.0**attempt, 15.0)
      print(
          f"⚠️ Webhook error on attempt {attempt}/{max_attempts}: {e}."
          f" Retrying in {sleep_for:.1f}s...",
          file=sys.stderr,
      )
      time.sleep(sleep_for)
      continue

    if resp.ok:
      return True

    if resp.status_code == 429:
      retry_after = 2.0
      header_val = resp.headers.get("Retry-After")
      if header_val:
        try:
          retry_after = max(float(header_val), 0.5)
        except ValueError:
          pass
      else:
        try:
          payload = resp.json()
          if "retry_after" in payload:
            retry_after = max(float(payload["retry_after"]), 0.5)
        except ValueError:
          pass

      if attempt == max_attempts:
        print(
            f"❌ Discord rate limit persisted after {max_attempts} attempts"
            " (HTTP 429).",
            file=sys.stderr,
        )
        return False

      print(
          f"⏳ Rate-limited by Discord (HTTP 429). Waiting {retry_after:.2f}s"
          f" (attempt {attempt}/{max_attempts})...",
          file=sys.stderr,
      )
      time.sleep(retry_after)
      continue

    if resp.status_code >= 500 and attempt < max_attempts:
      sleep_for = min(2.0**attempt, 15.0)
      print(
          f"⚠️ Discord server error (HTTP {resp.status_code}) on attempt"
          f" {attempt}/{max_attempts}. Retrying in {sleep_for:.1f}s...",
          file=sys.stderr,
      )
      time.sleep(sleep_for)
      continue

    print(
        f"❌ Discord error (HTTP {resp.status_code}): {resp.text}",
        file=sys.stderr,
    )
    return False

  return False


def main() -> int:
  posted_promos = load_cache(CACHE_FILE)
  session = build_session()

  print("🔍 Querying Epic Games Store API...")
  try:
    response = session.get(API_URL, timeout=15)
    response.raise_for_status()
    data = response.json()
  except Exception as e:
    print(f"❌ Failed to reach Epic Games API: {e}", file=sys.stderr)
    return 1

  elements = (
      data.get("data", {})
      .get("Catalog", {})
      .get("searchStore", {})
      .get("elements", [])
  )
  now = datetime.now(timezone.utc)
  new_posts = 0
  failed_posts = 0

  for item in elements:
    title = item.get("title")
    promotions = item.get("promotions") or {}
    promotional_offers = promotions.get("promotionalOffers", [])

    is_free_now = False
    raw_end_date = ""

    for offer_group in promotional_offers:
      offers = offer_group.get("promotionalOffers", [])
      for offer in offers:
        try:
          start = datetime.fromisoformat(
              offer["startDate"].replace("Z", "+00:00")
          )
          end = datetime.fromisoformat(offer["endDate"].replace("Z", "+00:00"))
          discount = offer.get("discountSetting", {}).get(
              "discountPercentage", -1
          )

          if start <= now <= end and discount == 0:
            is_free_now = True
            raw_end_date = offer.get("endDate", "")
            break
        except Exception:
          continue
      if is_free_now:
        break

    if not (is_free_now and title and raw_end_date):
      continue

    promo_key = f"{title}_{raw_end_date}"
    if promo_key in posted_promos:
      print(
          f"⏭️ Skipping '{title}' (already announced for window ending"
          f" {raw_end_date[:10]})"
      )
      continue

    description = item.get("description") or "No description provided."
    slug = (
        item.get("productSlug")
        or (
            item.get("offerMappings", [{}])[0].get("pageSlug")
            if item.get("offerMappings")
            else None
        )
        or (
            item.get("catalogNs", {}).get("mappings", [{}])[0].get("pageSlug")
            if item.get("catalogNs", {}).get("mappings")
            else None
        )
        or item.get("urlSlug")
    )
    game_url = (
        f"https://store.epicgames.com/p/{slug}"
        if slug
        else "https://store.epicgames.com/free-games"
    )

    key_images = item.get("keyImages", [])
    image_url = None
    for img in key_images:
      if img.get("type") in ["OfferImageWide", "DieselStoreFrontWide"]:
        image_url = img.get("url")
        break
    if not image_url and key_images:
      image_url = key_images[0].get("url")

    claim_by_value = format_claim_by(raw_end_date)

    embed = {
        "title": f"🎮 Free Game on Epic: {title}",
        "description": (
            (description[:350] + "...")
            if len(description) > 350
            else description
        ),
        "url": game_url,
        "color": 3447003,
        "fields": [
            {"name": "Price", "value": "~~100% Free~~", "inline": True},
            {"name": "Claim By", "value": claim_by_value, "inline": True},
        ],
        "footer": {"text": "Epic Games Promotion"},
    }

    if image_url:
      embed["image"] = {"url": image_url}

    print(f"📤 Sending '{title}' to Discord...")
    if post_discord_embed(session, WEBHOOK_URL, embed):
      print(f"✅ Successfully posted '{title}'")
      posted_promos.add(promo_key)
      new_posts += 1
      try:
        save_cache_atomic(CACHE_FILE, posted_promos)
      except Exception as e:
        print(
            f"⚠️ Warning: Posted '{title}', but failed to update cache: {e}",
            file=sys.stderr,
        )
      time.sleep(0.5)
    else:
      failed_posts += 1

  print(
      f"🏁 Finished. {new_posts} new announcement(s) sent, {failed_posts} failed."
  )
  return 1 if failed_posts > 0 else 0


if __name__ == "__main__":
  sys.exit(main())
