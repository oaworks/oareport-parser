#!/usr/bin/env python3
# explore.py

import os
import sys
import yaml
import argparse
import pandas as pd
import time
from datetime import datetime
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import StaleElementReferenceException, TimeoutException, NoSuchElementException

# Ensure parent directory is on sys.path for local package imports
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from extractors.utils import make_id
from extractors.utils import write_daily_csv
from export.google_sheets import upload_df_to_daily_gsheet_named

# Map CLI env to env tag
ENV_TAG_MAP = {
    "staging": "api",
    "dev": "beta"
}

# --------------------------------------------------------------------------- #
#  Configuration
# --------------------------------------------------------------------------- #
CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "../config/settings.yaml")
with open(CONFIG_PATH, "r") as f:
    CONFIG = yaml.safe_load(f)

# --------------------------------------------------------------------------- #
#  Selenium helpers
# --------------------------------------------------------------------------- #
def get_driver():
    options = webdriver.ChromeOptions()
    options.add_argument("--headless")
    options.add_argument("--disable-gpu")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--window-size=1920,1080")
    return webdriver.Chrome(options=options)

def explore_has_no_results(driver):
    return bool(
        driver.find_elements(
            By.XPATH,
            "//table[@id='explore_table']//tbody//td[contains(., 'No results found')]",
        )
    )

def explore_table_has_year_rows(driver):
    rows = driver.find_elements(By.XPATH, "//table[@id='explore_table']//tbody/tr")
    for row in rows:
        cells = row.find_elements(By.TAG_NAME, "td")
        if not cells:
            continue
        first_cell = cells[0].text.strip()
        if first_cell.isdigit() and len(first_cell) == 4:
            return True
    return False

def wait_for_year_breakdown_or_empty_state(driver, timeout=10):
    try:
        return WebDriverWait(driver, timeout).until(
            lambda d: (
                d.find_elements(By.ID, "explore_year_button")
                or explore_table_has_year_rows(d)
                or d.find_elements(By.XPATH, "//table[@id='explore_table']//tbody//td[contains(., 'No results found')]")
            )
        )
    except TimeoutException:
        return []

def describe_element_state(driver, by, selector):
    elements = driver.find_elements(by, selector)
    if not elements:
        return {
            "present": False,
        }

    el = elements[0]
    return {
        "present": True,
        "displayed": el.is_displayed(),
        "enabled": el.is_enabled(),
        "text": el.text.strip(),
        "outer_html": el.get_attribute("outerHTML"),
    }

def explore_debug_state(driver):
    return {
        "ready_state": driver.execute_script("return document.readyState"),
        "current_url": driver.current_url,
        "year_button": describe_element_state(driver, By.ID, "explore_year_button"),
        "all_time_button": describe_element_state(driver, By.ID, "all-time"),
        "toggle": describe_element_state(driver, By.ID, "toggle-data-view"),
        "table_row_count": len(driver.find_elements(By.XPATH, "//table[@id='explore_table']//tbody/tr")),
        "has_no_results": explore_has_no_results(driver),
        "has_year_rows": explore_table_has_year_rows(driver),
    }

def enable_year_breakdown(driver, url, delay_cfg):
    if explore_has_no_results(driver):
        print(f"[info] Explore: no results found for {url}; skipping URL")
        return False

    if explore_table_has_year_rows(driver):
        print(f"[info] Explore: {url} already shows year rows; skipping year-breakdown click")
        return True

    try:
        btn_year = WebDriverWait(driver, 15).until(
            EC.presence_of_element_located((By.ID, "explore_year_button"))
        )
    except TimeoutException:
        state = explore_debug_state(driver)
        raise RuntimeError(
            f"Explore year breakdown button never appeared for {url}. State: {state}"
        )

    for attempt in range(1, 4):
        try:
            driver.execute_script(
                "arguments[0].scrollIntoView({block: 'center'});",
                btn_year,
            )
            driver.execute_script("arguments[0].click();", btn_year)
            WebDriverWait(driver, 10).until(
                lambda d: explore_table_has_year_rows(d) or explore_has_no_results(d)
            )
            time.sleep(delay_cfg["data_load"])
            return not explore_has_no_results(driver)
        except (TimeoutException, StaleElementReferenceException):
            if attempt == 3:
                state = explore_debug_state(driver)
                raise RuntimeError(
                    f"Explore year breakdown click did not produce year rows for {url} after {attempt} attempts. State: {state}"
                )
            btn_year = driver.find_element(By.ID, "explore_year_button")

    if explore_has_no_results(driver):
        print(f"[info] Explore: no results found for {url}; skipping URL")
        return False

    if explore_table_has_year_rows(driver):
        return True

    state = explore_debug_state(driver)
    raise RuntimeError(
        f"Explore year breakdown did not load for {url}. State: {state}"
    )

def extract_table_data(driver):
    WebDriverWait(driver, 10).until(
        EC.presence_of_element_located((By.ID, "explore_table"))
    )

    # Wait until either the table header or a "No results found" message appears.
    try:
        WebDriverWait(driver, 10).until(
            lambda d: (
                d.find_elements(By.XPATH, "//table[@id='explore_table']//thead/tr")
                or d.find_elements(By.XPATH, "//table[@id='explore_table']//tbody//td[contains(., 'No results found')]")
                or d.find_elements(By.XPATH, "//table[@id='explore_table']//tbody/tr/td")
            )
        )
    except TimeoutException:
        return []

    # If the table explicitly reports no results, bail out early.
    if explore_has_no_results(driver):
        return []

    # Get headers
    header_rows = driver.find_elements(By.XPATH, "//table[@id='explore_table']//thead/tr")
    if not header_rows:
        # Header row may be missing when the table is empty.
        return []
    header_row = header_rows[0]
    headers = [th.text.strip() for th in header_row.find_elements(By.TAG_NAME, "th")]

    # Get body rows; if none, this will just return []
    data = []
    for row in driver.find_elements(By.XPATH, "//table[@id='explore_table']//tbody/tr"):
        cells = row.find_elements(By.TAG_NAME, "td")
        values = [cell.text.strip() for cell in cells]
        if len(values) != len(headers):
            # skip "No results found" row or malformed rows
            continue
        data.append(dict(zip(headers, values)))

    return data

# --------------------------------------------------------------------------- #
#  Core scraping routine
# --------------------------------------------------------------------------- #
def scrape_explore(env):
    """
    For every URL in settings.yaml → explore_urls[env]:
        • load page
        • switch to: All-time / yearly view / raw numbers
        • extract table (“All articles”)
        • if the “Preprints” radio is present, click it, re-extract table
    Returns a flattened DataFrame with one metric per row.
    """
    urls          = CONFIG.get("explore_urls", {}).get(env, [])
    xpaths        = CONFIG["xpaths"]
    delay_cfg     = CONFIG["delays"]
    years_to_keep = CONFIG["explore"]["years_to_keep"]

    driver   = get_driver()
    out_rows = []

    for url in urls:
        print(f"→ {url}")
        driver.get(url)
        time.sleep(delay_cfg["page_load"])
        url_rows_before = len(out_rows)

        # --- 1. Click all-time ---------------------------------------------------------- #
        btn_all_time = WebDriverWait(driver, 10).until(
            EC.element_to_be_clickable((By.XPATH, xpaths["all_time_button"]))
        )
        driver.execute_script("arguments[0].click();", btn_all_time)
        time.sleep(delay_cfg["data_load"])

        # --- 2. Click year-by-year breakdown -------------------------------------------- #
        wait_for_year_breakdown_or_empty_state(driver, timeout=10)
        if not enable_year_breakdown(driver, url, delay_cfg):
            continue

        # --- 3. Toggle to raw number mode ----------------------------------------------- #
        try:
            toggle = WebDriverWait(driver, 5).until(
                EC.presence_of_element_located((By.ID, "toggle-data-view"))
            )
            if toggle.get_attribute("aria-checked") == "true":   # “%” mode
                driver.execute_script("arguments[0].click();", toggle)
                WebDriverWait(driver, 10).until(
                    lambda d: d.find_element(By.ID, "toggle-data-view")
                              .get_attribute("aria-checked") == "false"
                )
                time.sleep(delay_cfg["data_load"])
        except Exception as e:
            print(f"[warn] raw-number toggle unavailable: {e}")

        # --- Helper to flatten a table into out_rows ------------------------------------ #
        def _flush_table(table: list[dict], label_suffix: str):
            if not table:
                return
            year_col  = next(iter(table[0]))            # first column is Year/KEY
            recent    = sorted(
                {int(r[year_col]) for r in table if r[year_col].isdigit()}
            )[-years_to_keep:]

            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            for r in table:
                yr = r[year_col]
                if yr.isdigit() and int(yr) not in recent:
                    continue
                for metric, val in r.items():
                    if metric == year_col:
                        continue
                    figure = f"{metric} {label_suffix}"
                    row = {
                        "range": yr,
                        "figure": figure,
                        "value": val.replace(",", ""),
                        "url": url,
                        "collection_time": ts,
                    }
                    row["id"] = make_id(row["range"], row["figure"], "explore", row["url"])
                    out_rows.append(row)

        # --- 4. Normal publications view ------------------------------------------------ #
        try:
            tbl = extract_table_data(driver)
        except (StaleElementReferenceException, NoSuchElementException, TimeoutException):
            print(f"[info] Explore: table missing/empty for {url}")
            tbl = []
        print(f"[info] Explore: {url} [All articles] -> {len(tbl)} table rows")
        _flush_table(tbl, "(Explore)")

        # --- 5. Optional: Preprints view ------------------------------------------------ #
        try:
            radio_pp = driver.find_element(By.ID, "filter_is_preprint")
            driver.execute_script("arguments[0].click();", radio_pp)
            time.sleep(delay_cfg["data_load"])
            tbl_pp = extract_table_data(driver)
            print(f"[info] Explore: {url} [Preprints] -> {len(tbl_pp)} table rows")
            _flush_table(tbl_pp, "(Explore – Preprints)")
        except Exception:
            # radio absent → silently ignore
            print(f"[info] Explore: no preprints table for {url}")

        url_rows_after = len(out_rows)
        if url_rows_after == url_rows_before:
            print(f"[info] Explore: no rows extracted for {url}")
        else:
            print(f"[info] Explore: {url} -> {url_rows_after - url_rows_before} flattened rows")

    driver.quit()
    return pd.DataFrame(
        out_rows,
        columns=["range", "figure", "value", "url", "collection_time", "id"]
    )

# --------------------------------------------------------------------------- #
#  CLI entry point
# --------------------------------------------------------------------------- #
def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--env", choices=["staging", "dev"], required=True,
                        help="Specify environment: staging, dev")
    args = parser.parse_args()

    df = scrape_explore(args.env)
    # Keep only the expected columns and handle empty safely
    if df.empty:
        print(f"[info] Explore: no rows for env={args.env}. Skipping CSV and Google Sheets upload.")
        return

    df = df[["range", "figure", "value", "url", "collection_time", "id"]]

    creds_file = CONFIG["google_sheets"]["creds_file"]
    folder_id = CONFIG["google_sheets"]["folder_id"]

    ENV_TAG_MAP = {"staging": "api", "dev": "beta"}
    env_tag = ENV_TAG_MAP[args.env]

    from extractors.utils import write_daily_csv
    from export.google_sheets import upload_df_to_daily_gsheet_named

    write_daily_csv(df=df, env_tag=env_tag, section="explore",
                    out_dir="snapshots", tz="Europe/London")

    upload_df_to_daily_gsheet_named(
        df=df,
        env_tag=env_tag,
        section="explore",
        folder_id=folder_id,
        creds_path=creds_file,
        tz="Europe/London",
    )

if __name__ == "__main__":
    main()
