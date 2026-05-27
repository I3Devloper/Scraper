import json
import os
import sys

script_dir = os.path.dirname(os.path.abspath(__file__))
if script_dir not in sys.path:
    sys.path.insert(0, script_dir)

import format_categories
import pandas as pd

# Load state abbreviations
with open(os.path.join(script_dir, 'state_abbreviations.json'), 'r', encoding='utf-8') as file:
    state_data = json.load(file)
    states_with_abbreviations = state_data['states']['abbreviations']

# Load Yelp categories (not directly used here, assumed used inside format_categories)
with open(os.path.join(script_dir, 'categories_listing.json'), 'r', encoding='utf-8') as file:
    categories_data = json.load(file)

def format_csv(business_info):
    formatted_data = []

    for info in business_info:
        try:
            # Format category paths
            categories_list = format_categories.get_category_paths(info["categories"])

            # Construct formatted row
            formatted_info = {
                "Listing Title": info.get("business_title", ""),
                "Listing SEO Title": f"{info.get('business_title', '')} {info.get('city', '')}",
                "Listing Email": "",
                "Listing URL": info.get("business_website", ""),
                "Listing Address": info.get("address", ""),
                "Listing Address2": "",
                "Listing country": "United States",
                "Listing Country Abbreviation": info.get("country", ""),
                "Listing Region": "",
                "Listing Region Abbreviation": "",
                "Listing State": states_with_abbreviations.get(info.get("state", ""), ""),
                "Listing State Abbreviation": info.get("state", ""),
                "Listing City": info.get("city", ""),
                "Listing City Abbreviation": "",
                "Listing Neighborhood": "",
                "Listing Neighborhood Abbreviation": "",
                "Listing Postal Code": info.get("zip_code", ""),
                "Listing Latitude": "",
                "Listing Longitude": "",
                "Listing Phone": info.get("display_phone", ""),
                "Listing Short Description": "",
                "Listing Long Description": "",
                "Listing SEO Description": "",
                "Listing Keywords": "",
                "Listing Renewal Data": "12/31/2050",
                "Listing Status": "Active",
                "Listing Level": "Silver",
                "Listing Category 1": categories_list[0] if len(categories_list) > 0 else '',
                "Listing Category 2": categories_list[1] if len(categories_list) > 1 else '',
                "Listing Category 3": categories_list[2] if len(categories_list) > 2 else '',
                "Listing Category 4": categories_list[3] if len(categories_list) > 3 else '',
                "Listing Category 5": categories_list[4] if len(categories_list) > 4 else '',
                "Listing Template": "New Listing Template",
                "Listing DB id": "",
                "Custom ID": "",
                "Account Username": "",
                "Account Password": "",
                "Account Contact First Name": "",
                "Account Contact Last Name": "",
                "Account Contact Company": "",
                "Account Contact Address": "",
                "Account Contact Address2": "",
                "Account Contact Country": "",
                "Account Contact State": "",
                "Account Contact City": "",
                "Account Contact Postal Code": "",
                "Account Contact Phone": "",
                "Account Contact Email": "",
                "Account Contact URL": "",
            }

            formatted_data.append(formatted_info)

        except Exception as e:
            print(f"Error formatting record for business '{info.get('business_title', '')}': {e}")

    if formatted_data:
        try:
            df = pd.DataFrame(formatted_data)
            return df
        except Exception as e:
            return f'❌ Error: CSV file generation failed. {e}'
    else:
        return '❌ Error: No data to save in CSV file.'
