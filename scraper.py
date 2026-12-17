import os
import io
import time
from datetime import datetime, timedelta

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

# --- Configuration (Adjust these if needed) ---
URL = "https://www.gazette.vic.gov.au/gazette_bin/gazette_archives.cfm?bct=home|recentgazettes|gazettearchives"
BASE_URL = "https://www.gazette.vic.gov.au"
LOG_FILE = "seen_links.txt"
LOOKBACK_DAYS = 7  # How many days back to check for missed Gazettes

# Browser-like headers so the website doesn't ignore our script
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-AU,en;q=0.9",
}

# Initialize the Gemini AI client using your GitHub Secret
client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=2, min=5, max=20),
    retry=retry_if_exception_type(requests.exceptions.RequestException),
    reraise=True,
)
def fetch_url(target_url, timeout=20):
    """Fetches a web page or PDF with browser headers, a timeout, and auto-retries."""
    response = requests.get(target_url, headers=HEADERS, timeout=timeout)
    response.raise_for_status()
    return response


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
    """Sends one combined update message to Telegram (handles long messages safely)."""
    token = os.getenv("TELEGRAM_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")

    if not token or not chat_id:
        print("Missing Telegram credentials. Skipping notification.")
        return

    # Build the message header
    message = f"🔔 *GAZETTE UPDATE: {datetime.now().strftime('%d %b %Y')}*\n"
    message += f"Found {len(new_gazettes)} new items.\n\n"

    # Add the AI summary section if any Special Gazettes were found
    if batch_summary:
        message += f"🤖 *AI Summary of Specials:*\n{batch_summary}\n\n"

    # Add direct clickable links for every new Gazette
    message += "🔗 *Direct Links:*\n"
    for g in new_gazettes:
        emoji = "🚨" if "Special" in g["name"] else "📅"
        message += f"{emoji} [{g['name']}]({g['url']})\n"

    # Telegram limits messages to 4096 characters, so split if needed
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
    """Main function: checks archive, downloads Specials, summarizes, and notifies."""
    # 1. Fetch the Gazette archive page safely
    try:
        print(f"Checking Gazette archive: {URL}")
        response = fetch_url(URL, timeout=20)
    except requests.exceptions.RequestException as e:
        print(f"⚠️ Gazette website did not respond after 3 attempts: {e}")
        print("Exiting cleanly — will try again on the next scheduled run.")
        return

    soup = BeautifulSoup(response.text, "html.parser")
    all_links = soup.find_all("a", href=lambda x: x and x.endswith(".pdf"))

    # 2. Load the list of already-seen links from memory
    seen_links = []
    if os.path.exists(LOG_FILE):
        with open(LOG_FILE, "r") as f:
            seen_links = f.read().splitlines()

    # 3. Filter for new Gazettes published within the last LOOKBACK_DAYS
    new_gazettes = []
    cutoff_date = datetime.now() - timedelta(days=LOOKBACK_DAYS)

    for link_tag in reversed(all_links):
        full_url = BASE_URL + link_tag["href"]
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
                pdf_res = fetch_url(g["url"], timeout=25)
                reader = PdfReader(io.BytesIO(pdf_res.content))
                g["text_content"] = reader.pages[0].extract_text()[:2000]
                batch_queue.append(g)
                time.sleep(1)  # Gentle pause between downloads
            except Exception as e:
                print(f"Could not read PDF for {g['name']}: {e}")
                g["text_content"] = "Could not read PDF."

    # 5. Request one batched AI summary for all Specials
    batch_summary = ""
    if batch_queue:
        try:
            print("Requesting batched AI summary...")
            batch_summary = get_batch_summary(batch_queue)
        except Exception as e:
            print(f"AI Summary error: {e}")
            batch_summary = "AI Summary hit quota limit. Please use the links below."

    # 6. Send the single master notification to Telegram
    send_master_notification(new_gazettes, batch_summary)

    # 7. Save updated history so we don't repeat these next time
    with open(LOG_FILE, "w") as f:
        current_seen = seen_links + [g["url"] for g in new_gazettes]
        f.write("\n".join(current_seen[-50:]))

    print(f"Done! Processed {len(new_gazettes)} new Gazette(s).")


if __name__ == "__main__":
    check_for_updates()
