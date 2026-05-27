import streamlit as st
import os
import pandas as pd

def ensure_directory_exists(full_directory):
    #Create the directory if it doesn't already exist.
    if not os.path.exists(full_directory):
        os.makedirs(full_directory)
        st.info(f"Directory created.")

def update_selected_option():
    st.session_state.selected_option = st.session_state['action_for_csv_file_generation']
    # Reset the append button session when changing options
    st.session_state.append_file_button_session = False

def set_append_file_button_session():
    st.session_state.append_file_button_session = True

def set_create_file_button_session():
    st.session_state.create_file_button_session = True

    
#specify the path of the csv file you want to save
def list_csv_files(full_directory):
    #list all the csv files in the specified path
    return [file for file in os.listdir(full_directory) if file.endswith('.csv')]

def identify_duplicates(existing_data, new_data):
    duplicates = existing_data.merge(new_data, on=["Listing Title", "Listing Address"], suffixes=('_old', '_new'))

    duplicate_records = []

    for _, row in duplicates.iterrows():
        old_row = row.filter(regex='_old').to_dict()
        new_row = row.filter(regex='_new').to_dict()
        
        # Append each old/new pair as a record with keys for clear identification
        duplicate_records.append({'Old': old_row, 'New': new_row})

    # Convert the list of duplicate records into a DataFrame
    duplicate_df = pd.DataFrame(duplicate_records)
    
    st.write("Duplicate Records:")
    st.write(duplicate_df)

    return duplicate_df

def append_to_csv(data, full_directory):
    ensure_directory_exists(full_directory)
    csv_files = list_csv_files(full_directory)
    try:
        if csv_files:
            # Select the file to append to
            append_to_file_name = st.selectbox('Select the CSV file to append', csv_files, index=None, placeholder='Select the file..', key='append_to_file_select')
            if st.button('Append file', on_click=set_append_file_button_session) or st.session_state.append_file_button_session:
                # Append data to the selected file
                append_to_file_path = os.path.join(full_directory, append_to_file_name)

                # Check if the file is empty or not
                file_is_empty = os.path.getsize(append_to_file_path) > 0
                
                st.write(f'new data length: {len(data)}')

                # Load existing data from the file
                if file_is_empty:
                    existing_data = pd.read_csv(append_to_file_path)
                else:
                    existing_data = pd.DataFrame(columns=data.columns)  # Empty DataFrame with the same columns as `data`
                    st.write(f'existing data length: {len(existing_data)}')
                
                duplicates = identify_duplicates(existing_data, data)

                # Remove duplicates from existing_data based on 'Listing Title' and 'Listing Address'
                existing_data = existing_data[~existing_data.set_index(["Listing Title", "Listing Address"]).index.isin(
                    data.set_index(["Listing Title", "Listing Address"]).index
                )]

                # Concatenate existing data with new data and remove duplicates, keeping only the latest
                updated_data = pd.concat([existing_data, data]).drop_duplicates(subset=["Listing Title", "Listing Address"], keep='last')

                if not updated_data.empty:
                    # Save the updated data back to the CSV file
                    updated_data.to_csv(append_to_file_path, mode='w', index=False, header=True)
                    
                    del st.session_state.append_file_button_session
                    st.session_state.last_saved_csv_path = append_to_file_path

                    return f'{len(updated_data)} new row(s) successfully appended to {append_to_file_name}'
                else:
                    st.info("No new data to append. All rows are duplicates.")
                    return "No new data to append. All rows are duplicates."

            else:
                st.warning("Append file button is not clicked")
        else:
            st.warning('No CSV files found in the current directory. Please create new CSV file.')

    except Exception as e:
        # st.error(f'Error in appending the data to {append_to_file_name} file: {e}')
        return f'Error in appending the data to {append_to_file_name} file: {e}'

def create_new_file(data, full_directory):
    ensure_directory_exists(full_directory)
    new_file_name = st.text_input('Enter the name for the new CSV file (with .csv extension):', key='new_file_name_input')
    try:
        if st.button('Create new file', on_click=set_create_file_button_session) or st.session_state.create_file_button_session:
            if new_file_name.endswith('.csv'):
                new_file_path = os.path.join(full_directory, new_file_name)
                data.to_csv(new_file_path, index=False)
                st.session_state.create_file_button_session = False
                st.session_state.last_saved_csv_path = new_file_path
                return f'Success: {new_file_name} file generated.'
            else:
                st.warning('Please enter a valid .csv filename.')
                return None
        else:
            return None
    except Exception as e:
        st.session_state.create_file_button_session = False
        return f'{e}'


# ─── Bayouhub bridge ─────────────────────────────────────────────────────────

# Resolve relative to this file so the project can be moved anywhere
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.dirname(_SCRIPT_DIR)
BAYOUHUB_CSV = os.path.join(_PROJECT_ROOT, 'data', 'silver', 'new_testing_silver_v2.csv')
BAYOUHUB_COLUMNS = [
    'Listing Title', 'Listing Email', 'Listing URL', 'Listing Address',
    'Listing Short Description', 'Listing Long Description'
]


def _clean_value(val):
    """Strip whitespace and normalise empty/NaN values to blank."""
    if pd.isna(val):
        return ''
    val = str(val).strip()
    return val if val else ''


def append_to_bayouhub(data):
    """
    Append newly scraped businesses to the bayouhub scraper input CSV.
    Deduplicates by Listing Title + Listing Address + Listing URL.
    Skips rows that already exist.
    """
    try:
        # Ensure the bayouhub directory exists
        bayouhub_dir = os.path.dirname(BAYOUHUB_CSV)
        if bayouhub_dir and not os.path.exists(bayouhub_dir):
            os.makedirs(bayouhub_dir, exist_ok=True)

        # Extract only the columns the bayouhub scraper expects
        available_cols = [col for col in BAYOUHUB_COLUMNS if col in data.columns]
        if not available_cols:
            st.warning("Bayouhub sync skipped: no matching columns found in scraped data.")
            return

        bayou_data = data[available_cols].copy()

        # Clean every cell
        for col in bayou_data.columns:
            bayou_data[col] = bayou_data[col].apply(_clean_value)

        # Back-fill any missing target columns with blank
        for col in BAYOUHUB_COLUMNS:
            if col not in bayou_data.columns:
                bayou_data[col] = ''

        bayou_data = bayou_data[BAYOUHUB_COLUMNS]

        # Build composite dedup key
        bayou_data['_dup_key'] = (
            bayou_data['Listing Title'].str.lower().str.strip() + '|' +
            bayou_data['Listing Address'].str.lower().str.strip() + '|' +
            bayou_data['Listing URL'].str.lower().str.strip()
        )

        # Load existing bayouhub data and build key set
        if os.path.isfile(BAYOUHUB_CSV) and os.path.getsize(BAYOUHUB_CSV) > 0:
            # keep_default_na=False prevents pandas from interpreting the string 'N/A' as NaN
            existing = pd.read_csv(BAYOUHUB_CSV, encoding='utf-8', keep_default_na=False)
            existing['_dup_key'] = (
                existing['Listing Title'].astype(str).str.lower().str.strip() + '|' +
                existing['Listing Address'].astype(str).str.lower().str.strip() + '|' +
                existing['Listing URL'].astype(str).str.lower().str.strip()
            )
            existing_keys = set(existing['_dup_key'])
        else:
            existing_keys = set()

        # Keep only truly new rows
        new_rows = bayou_data[~bayou_data['_dup_key'].isin(existing_keys)].copy()
        new_rows = new_rows.drop(columns=['_dup_key'])

        if new_rows.empty:
            st.info("Bayouhub: 0 new rows added; all businesses already exist in new_testing_silver_v2.csv.")
            return

        # Append (create header if file is new/empty)
        file_exists = os.path.isfile(BAYOUHUB_CSV) and os.path.getsize(BAYOUHUB_CSV) > 0
        new_rows.to_csv(
            BAYOUHUB_CSV,
            mode='a',
            index=False,
            header=not file_exists,
            encoding='utf-8'
        )
        st.success(
            f"Bayouhub: {len(new_rows)} new business(es) appended to new_testing_silver_v2.csv"
        )

    except Exception as e:
        st.warning(f"Bayouhub sync failed: {e}")


def generate_csv(data, location):
    # ─── Phase 2: Bayouhub prompt (shown after local CSV is saved) ────────────
    if st.session_state.get('bayouhub_prompt'):
        st.subheader("Next Step")
        st.write(st.session_state.get('last_csv_result', ''))

        col1, col2 = st.columns(2)
        with col1:
            if st.button('Append to new_testing_silver_v2.csv', key='btn_append_bayouhub'):
                append_to_bayouhub(data)
                st.session_state.pop('bayouhub_prompt', None)
                return st.session_state.get('last_csv_result', '')
        with col2:
            if st.button('Continue', key='btn_continue_no_bayouhub'):
                st.session_state.pop('bayouhub_prompt', None)
                return st.session_state.get('last_csv_result', '')

        # Prompt is visible but no button clicked yet; suppress downstream UI
        return None

    # ─── Phase 1: Local file creation / append ────────────────────────────────
    directory = os.path.join(_PROJECT_ROOT, 'data', 'raw')
    location = '-'.join(location.split(', ')).lower()
    options = ['Create a new CSV file', 'Append to existing CSV file']

    if 'selected_option' not in st.session_state:
        st.session_state.selected_option = options[0]

    if 'append_file_button_session' not in st.session_state:
        st.session_state.append_file_button_session = False

    if 'create_file_button_session' not in st.session_state:
        st.session_state.create_file_button_session = False

    st.selectbox(
        'What would you like to do?',
        options,
        index=options.index(st.session_state.selected_option),
        on_change=update_selected_option,
        key='action_for_csv_file_generation'
    )

    selected_option_index = options.index(st.session_state.selected_option)
    try:
        full_directory = os.path.join(directory, location)
        result = create_new_file(data, full_directory) if selected_option_index == 0 else append_to_csv(data, full_directory)

        # Transition to bayouhub prompt phase after successful local save
        if result is not None and not str(result).startswith('Error'):
            st.session_state.bayouhub_prompt = True
            st.session_state.last_csv_result = result
            st.rerun()

        return result
    except Exception as e:
        st.warning(f'Error: Select correct option to perform operation  {e}')
