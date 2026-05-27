import json
import os

# Load JSON structure using absolute path so it works from root launcher
json_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'categories_listing.json')
with open(json_path, 'r', encoding='utf-8') as file:
    category_data = json.load(file)

category_dict = {category["alias"].lower(): category for category in category_data}

# Function to recursively search and build path
def find_category_hierarchy(target):
    target = target.lower()

    # Find the category by title (case-insensitive)
    current_category = next(
        (cat for cat in category_dict.values() if cat["title"].lower() == target),
        None
    )
    hierarchy_list = []

    while current_category:
        hierarchy_list.insert(0, current_category["title"])
        parent_alias = current_category.get("parent_alias", "")
        parent_alias = parent_alias.lower() if parent_alias else None
        current_category = category_dict.get(parent_alias) if parent_alias else None

    return ' -> '.join(hierarchy_list)

# Main function to get paths for each input category
def get_category_paths(inputs):
    try:
        result = [find_category_hierarchy(category) for category in inputs]
        return result
    except Exception as e:
        return f'Error in formatting categories: {e}'

# Example usage:
if __name__ == "__main__":
    test_inputs = ['Yoga', 'Coffee & Tea', 'Plumbing']
    paths = get_category_paths(test_inputs)
    for p in paths:
        print(p)
