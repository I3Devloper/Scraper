import os
import json

import requests
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(__file__), '..', '.env'))

api_key = os.getenv("YELP_API_KEY")

def get_categories_with_alias():
    url = "https://api.yelp.com/v3/categories"
    headers = {
        "Authorization": f"Bearer {api_key}"
    }

    try:
        response = requests.get(url, headers=headers)
        response.raise_for_status()
        data = response.json()
    except requests.RequestException as e:
        return f"API request failed: {e}"
    except json.JSONDecodeError:
        return "Failed to parse JSON response."

    updated_data = []
    for item in data.get("categories", []):
        parent = item["parent_aliases"][0] if item.get("parent_aliases") else ''
        filtered_item = {
            "title": item.get("title", ""),
            "alias": item.get("alias", ""),
            "parent_alias": parent
        }
        updated_data.append(filtered_item)

    try:
        with open('categories_listing.json', 'w', encoding='utf-8') as file:
            json.dump(updated_data, file, indent=4, ensure_ascii=False)
        return "Successfully saved categories_listing.json"
    except Exception as e:
        return f"Failed to save data: {e}"

if __name__ == "__main__":
    result = get_categories_with_alias()
    print(result)
