import os
import csv

import requests
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(__file__), '..', '.env'))

API_KEY = os.getenv("YELP_API_KEY_3")
URL = "https://api.yelp.com/v3/categories"

headers = {
    "Authorization": f"Bearer {API_KEY}"
}

resp = requests.get(URL, headers=headers)

# Debug if it fails
print(resp.status_code)
print(resp.text)

if resp.status_code == 200:
    cats = resp.json()['categories']

    with open("yelp_categories.csv", "w", newline='', encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(['Alias', 'Title', 'Parent Aliases'])

        for cat in cats:
            writer.writerow([
                cat['alias'],
                cat['title'],
                " → ".join(cat.get('parent_aliases', []))
            ])
else:
    print("Failed to fetch categories")
