import os
import io
import time
from datetime import datetime, timedelta
from urllib.parse import quote

import requests
from bs4 import BeautifulSoup
from pypdf import PdfReader
from google import genai
from google.genai import errors
from tenacity import (
    retry,
    stop_after_attempt,
    wait_exponential,
    retry_if_exception_type,
)

# --- Configuration ---
URL = "https://www.gazette.vic.gov.au/gazette_bin/gazette_archives.cfm?bct=home|recentgazettes|gazettearchives"
BASE_URL = "https://www.gazette.vic.gov.au"
LOG_FILE = "seen_links.txt"
LOOKBACK_DAYS = 7

# Browser-like headers
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-AU,en;q=0.9",
}

client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))


def fetch_with_fallback(target_url, timeout=15, is_pdf=False):
    """
    1. Tries to fetch the URL directly.
    2. If GitHub's IP is blocked/times out, falls back to a public proxy relay
       (only for the public Gazette URL — never sends your API keys).
    """
    # Attempt 1: Direct connection
    try:
        res = requests.get(target_url, headers=HEADERS, timeout=timeout)
        res.raise_for_status()
        return res.content
    except requests.exceptions.RequestException as e:
        print(f"Direct connection failed ({e}). Trying public relay fallback...")

    # Attempt 2: Fallback via api.allorigins.win (returns raw content)
    # Note: Best for HTML pages and small PDFs
    relay_url = f"https://api.allorigins.win/raw?url={quote(target_url, safe='')}"
    try:
        res = requests.get(relay_url, headers=HEADERS, timeout=timeout + 10)
        res.raise_for_status()
        if not is_pdf and "<html" not in res.text.lower() and "<a " not in res.text.lower():
            raise ValueError("Relay did not return valid HTML.")
        print("Success via relay fallback!")
        return res.content
    except Exception as e:
        raise RuntimeError(f"Both direct and relay fetch failed: {e}")


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=2, min=5, max=30),
    retry=retry_if_exception_type(errors.ClientError),
)
def get_batch_summary(gazette_data_list):
    """Combines multiple Special Gazettes into one single Gemini AI request."""
    if not gazette_data_list:
        return ""

    combined_input = (
        "Briefly summarize the key notices for EACH of these "
        "Victorian Special Gazettes in 2-3 bullet points:\n\n"
    )
    for item in gazette_data_list:
        combined_input += f"--- GAZETTE: {item['name']} ---\n{item['text_content']}\n\n"

    response = client.models.generate_content(
        model="gemini-2.0-flash-lite",
        contents=combined_input[:12000],
    )
    return response.text


def send_master_notification(new_gazettes, batch_summary):
    """Sends one combined update message to Telegram."""
    token = os.getenv("TELEGRAM_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")

    if not token or not chat_id:
        print("Missing Telegram credentials. Skipping notification.")
        return

    message = f"🔔 *GAZETTE UPDATE: {datetime.now().strftime('%d %b %Y')}*\n"
    message += f"Found {len(new_gazettes)} new items.\n\n"

    if batch_summary:
        message += f"🤖 *AI Summary of Specials:*\n{batch_summary}\n\n"

    message += "🔗 *Direct Links:*\n"
    for g in new_gazettes:
        emoji = "🚨" if "Special" in g["name"] else "📅"
        message += f"{emoji} [{g['name']}]({g['url']})\n"

    telegram_url = f"https://api.telegram.org/bot{token}/sendMessage"
    for i in range(0, len(message), 4000):
        requests.post(
            telegram_url,
            data={
                "chat_id": chat_id,
                "text": message[i : i + 4000],
                "parse_mode": "Markdown",
            },
            timeout=15,
        )


def check_for_updates():
    """Main function: checks archive (with fallback), downloads Specials, summarizes, notifies."""
    # 1. Fetch the Gazette archive page
    try:
        print(f"Checking Gazette archive: {URL}")
        html_bytes = fetch_with_fallback(URL, timeout=15, is_pdf=False)
        html_text = html_bytes.decode("utf-8", errors="ignore")
    except Exception as e:
        print(f"⚠️ Could not reach Gazette website: {e}")
        print("Exiting cleanly — will try again on the next scheduled run.")
        return

    soup = BeautifulSoup(html_text, "html.parser")
    all_links = soup.find_all("a", href=lambda x: x and x.endswith(".pdf"))

    # 2. Load history
    seen_links = []
    if os.path.exists(LOG_FILE):
        with open(LOG_FILE, "r") as f:
            seen_links = f.read().splitlines()

    # 3. Filter for new Gazettes within LOOKBACK_DAYS
    new_gazettes = []
    cutoff_date = datetime.now() - timedelta(days=LOOKBACK_DAYS)

    for link_tag in reversed(all_links):
        href = link_tag["href"]
        full_url = href if href.startswith("http") else BASE_URL + href
        name = link_tag.text.strip()
        try:
            date_str = name.split("Dated ")[1]
            gazette_date = datetime.strptime(date_str, "%d %B %Y")
            if gazette_date >= cutoff_date and full_url not in seen_links:
                new_gazettes.append({"name": name, "url": full_url})
        except (IndexError, ValueError):
            continue

    if not new_gazettes:
        print("No new updates found.")
        return

    # 4. Download & extract first-page text for Special Gazettes only
    batch_queue = []
    for g in new_gazettes:
        if "Special" in g["name"]:
            try:
                print(f"Downloading Special Gazette: {g['name']}")
                pdf_bytes = fetch_with_fallback(g["url"], timeout=20, is_pdf=True)
                reader = PdfReader(io.BytesIO(pdf_bytes))
                g["text_content"] = reader.pages[0].extract_text()[:2000]
                batch_queue.append(g)
                time.sleep(1)
            except Exception as e:
                print(f"Could not read PDF for {g['name']}: {e}")
                g["text_content"] = "Could not read PDF."

    # 5. Request batched AI summary
    batch_summary = ""
    if batch_queue:
        try:
            print("Requesting batched AI summary...")
            batch_summary = get_batch_summary(batch_queue)
        except Exception as e:
            print(f"AI Summary error: {e}")
            batch_summary = "AI Summary hit quota limit. Please use the links below."

    # 6. Send Telegram notification
    send_master_notification(new_gazettes, batch_summary)

    # 7. Save updated history
    with open(LOG_FILE, "w") as f:
        current_seen = seen_links + [g["url"] for g in new_gazettes]
        f.write("\n".join(current_seen[-50:]))

    print(f"Done! Processed {len(new_gazettes)} new Gazette(s).")


if __name__ == "__main__":
    check_for_updates()
