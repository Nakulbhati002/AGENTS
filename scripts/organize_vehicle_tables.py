#!/usr/bin/env python3
import os
import sys
import argparse
import hashlib
from typing import List, Tuple, Optional, Dict

import clickhouse_connect


def env_or_default(name: str, default: Optional[str]) -> Optional[str]:
    value = os.environ.get(name)
    return value if value is not None and value != "" else default


def quote_identifier(identifier: str) -> str:
    # ClickHouse supports backticks for identifiers
    return f"`{identifier.replace('`', '``')}`"


def quote_literal(value: str) -> str:
    # Single-quote escape for SQL string literal
    return "'" + value.replace("'", "''") + "'"


def sanitize_table_name(raw_name: str) -> str:
    # Keep alphanumerics only; remove spaces and punctuation
    cleaned = ''.join(ch for ch in raw_name if ch.isalnum())
    if not cleaned:
        cleaned = 'UNKNOWN_MANUFACTURER'
    # Ensure not starting with a digit
    if cleaned[0].isdigit():
        cleaned = 'T_' + cleaned
    # Uppercase for consistency
    return cleaned.upper()


def unique_table_name(base: str, original_value: str, used: Dict[str, str]) -> str:
    # Ensure uniqueness across different manufacturers that collapse to same sanitized name
    if base not in used:
        used[base] = original_value
        return base
    # Same manufacturer value, allow reuse
    if used[base] == original_value:
        return base
    # Different original values mapped to same base; append short hash
    short_hash = hashlib.sha1(original_value.encode('utf-8')).hexdigest()[:6].upper()
    candidate = f"{base}_{short_hash}"
    # In rare case of collision, loop with more chars
    extra = 8
    while candidate in used and used[candidate] != original_value:
        short_hash = hashlib.sha1((original_value + str(extra)).encode('utf-8')).hexdigest()[:6].upper()
        candidate = f"{base}_{short_hash}"
        extra += 1
    used[candidate] = original_value
    return candidate


def detect_columns(client, database: str, table: str) -> List[Tuple[str, str]]:
    columns_query = f"""
    SELECT name, type
    FROM system.columns
    WHERE database = {quote_literal(database)} AND table = {quote_literal(table)}
    ORDER BY position
    """
    result = client.query(columns_query)
    return [(row[0], row[1]) for row in result.result_rows]


def autodetect_manufacturer_and_model(columns: List[Tuple[str, str]]) -> Tuple[Optional[str], Optional[str]]:
    manufacturer_col = None
    model_col = None
    for col_name, col_type in columns:
        col_lower = col_name.lower()
        if not manufacturer_col and any(keyword in col_lower for keyword in ['maker', 'manufacturer', 'make', 'brand', 'mfg']):
            manufacturer_col = col_name
        if not model_col and 'model' in col_lower:
            model_col = col_name
    return manufacturer_col, model_col


def fetch_manufacturers(client, table: str, manufacturer_col: str) -> List[str]:
    q = f"""
    SELECT DISTINCT {quote_identifier(manufacturer_col)} AS manufacturer
    FROM {quote_identifier(table)}
    WHERE {quote_identifier(manufacturer_col)} IS NOT NULL
      AND {quote_identifier(manufacturer_col)} != ''
    ORDER BY {quote_identifier(manufacturer_col)}
    """
    result = client.query(q)
    return [row[0] for row in result.result_rows]


def create_and_populate_table(
    client,
    source_table: str,
    manufacturer_col: str,
    model_col: str,
    manufacturer_value: str,
    table_name: str,
):
    # Create table with identical structure
    create_table_sql = f"""
    CREATE TABLE IF NOT EXISTS {quote_identifier(table_name)}
    ENGINE = MergeTree()
    ORDER BY tuple()
    AS SELECT *
    FROM {quote_identifier(source_table)}
    WHERE {quote_identifier(manufacturer_col)} = {quote_literal(manufacturer_value)}
    LIMIT 0
    """
    client.command(create_table_sql)

    # Populate table
    insert_sql = f"""
    INSERT INTO {quote_identifier(table_name)}
    SELECT *
    FROM {quote_identifier(source_table)}
    WHERE {quote_identifier(manufacturer_col)} = {quote_literal(manufacturer_value)}
    """
    client.command(insert_sql)

    # Counts
    count_sql = f"SELECT count() FROM {quote_identifier(table_name)}"
    model_count_sql = f"SELECT count(DISTINCT {quote_identifier(model_col)}) FROM {quote_identifier(table_name)}"

    count = client.query(count_sql).result_rows[0][0]
    model_count = client.query(model_count_sql).result_rows[0][0]
    return count, model_count


def ensure_summary_table(client):
    summary_sql = """
    CREATE TABLE IF NOT EXISTS manufacturer_tables_summary
    (
        manufacturer String,
        table_name String,
        record_count UInt64,
        model_count UInt64,
        created_date DateTime DEFAULT now()
    )
    ENGINE = MergeTree()
    ORDER BY manufacturer
    """
    client.command(summary_sql)


def main():
    parser = argparse.ArgumentParser(description="Create per-manufacturer tables and a summary table in ClickHouse.")
    parser.add_argument('--host', default=env_or_default('CLICKHOUSE_HOST', 'localhost'))
    parser.add_argument('--port', type=int, default=int(env_or_default('CLICKHOUSE_PORT', '8123')))
    parser.add_argument('--username', default=env_or_default('CLICKHOUSE_USER', 'hello'))
    parser.add_argument('--password', default=env_or_default('CLICKHOUSE_PASSWORD', 'changeme'))
    parser.add_argument('--database', default=env_or_default('CLICKHOUSE_DATABASE', 'vehicleee'))
    parser.add_argument('--table', default=env_or_default('CLICKHOUSE_TABLE', 'vehiclemssuu'))
    parser.add_argument('--manufacturer-col', default=env_or_default('MANUFACTURER_COL', None))
    parser.add_argument('--model-col', default=env_or_default('MODEL_COL', None))
    parser.add_argument('--dry-run', action='store_true', help='Detect and list actions without creating or inserting tables')

    args = parser.parse_args()

    print("Connecting to ClickHouse ...")
    client = clickhouse_connect.get_client(
        host=args.host,
        port=args.port,
        username=args.username,
        password=args.password,
        database=args.database,
    )
    print("Connected to ClickHouse successfully!\n")

    try:
        print("Fetching table structure ...")
        columns = detect_columns(client, args.database, args.table)
        if not columns:
            print(f"No columns found for {args.database}.{args.table}")
            sys.exit(1)

        print("\nAvailable columns in", args.table)
        for name, typ in columns:
            print(f"  - {name} ({typ})")

        manufacturer_col = args.manufacturer_col
        model_col = args.model_col

        if not manufacturer_col or not model_col:
            auto_mfg, auto_model = autodetect_manufacturer_and_model(columns)
            manufacturer_col = manufacturer_col or auto_mfg
            model_col = model_col or auto_model

        if not manufacturer_col or not model_col:
            print("\n⚠ Could not auto-detect manufacturer and/or model columns!")
            print(f"Detected - Manufacturer: {manufacturer_col}, Model: {model_col}")
            sys.exit(1)

        print(f"\n✓ Using columns - Manufacturer: '{manufacturer_col}', Model: '{model_col}'")

        print("\nFetching unique manufacturers ...")
        manufacturers = fetch_manufacturers(client, args.table, manufacturer_col)
        print(f"\nFound {len(manufacturers)} unique manufacturers")
        preview = manufacturers[:20]
        if preview:
            print("\nManufacturers found:")
            for i, mfg in enumerate(preview, 1):
                print(f"  {i}. {mfg}")
            if len(manufacturers) > len(preview):
                print(f"  ... and {len(manufacturers) - len(preview)} more")

        created_tables = []
        failed_tables = []

        print("\n" + "=" * 80)
        print("Creating tables for each manufacturer ..." + (" (dry-run)" if args.dry_run else ""))
        print("=" * 80)

        used_names: Dict[str, str] = {}

        for manufacturer in manufacturers:
            base_name = sanitize_table_name(manufacturer)
            table_name = unique_table_name(base_name, manufacturer, used_names)

            if args.dry_run:
                print(f"DRY-RUN ✓ Would create table: {table_name} for manufacturer: {manufacturer}")
                continue

            try:
                records, model_count = create_and_populate_table(
                    client=client,
                    source_table=args.table,
                    manufacturer_col=manufacturer_col,
                    model_col=model_col,
                    manufacturer_value=manufacturer,
                    table_name=table_name,
                )
                created_tables.append({
                    'manufacturer': manufacturer,
                    'table_name': table_name,
                    'records': records,
                    'models': model_count,
                })
                print(f"✓ Created: {table_name}")
                print(f"  Manufacturer: {manufacturer}")
                print(f"  Total Records: {records:,}")
                print(f"  Unique Models: {model_count}")
                print()
            except Exception as e:
                failed_tables.append({
                    'manufacturer': manufacturer,
                    'table_name': table_name,
                    'error': str(e),
                })
                print(f"✗ Failed: {table_name} ({manufacturer})")
                print(f"  Error: {str(e)}")
                print()

        # Summary
        print("\n" + "=" * 80)
        print("SUMMARY")
        print("=" * 80)
        if not args.dry_run:
            print(f"Total manufacturer tables created: {len(created_tables)}")
            print(f"Total failures: {len(failed_tables)}")
        else:
            print(f"Total manufacturer tables to create: {len(manufacturers)} (dry-run)")

        if not args.dry_run and created_tables:
            print("\n--- All Created Tables ---")
            total_records = 0
            for i, table in enumerate(created_tables, 1):
                print(f"{i}. {table['table_name']}")
                print(f"   Manufacturer: {table['manufacturer']}")
                print(f"   Records: {table['records']:,}")
                print(f"   Models: {table['models']}")
                total_records += table['records']
            print(f"\nTotal records across all tables: {total_records:,}")

        # Create summary table
        print("\n" + "=" * 80)
        print("Creating summary table ..." + (" (skipped in dry-run)" if args.dry_run else ""))
        print("=" * 80)
        if not args.dry_run:
            try:
                ensure_summary_table(client)
                client.command("TRUNCATE TABLE manufacturer_tables_summary")
                for table in created_tables:
                    insert_summary = f"""
                    INSERT INTO manufacturer_tables_summary
                    (manufacturer, table_name, record_count, model_count)
                    VALUES (
                        {quote_literal(table['manufacturer'])},
                        {quote_literal(table['table_name'])},
                        {table['records']},
                        {table['models']}
                    )
                    """
                    client.command(insert_summary)
                print("✓ Summary table created: manufacturer_tables_summary")
                print("\nYou can query it with:")
                print("  SELECT * FROM manufacturer_tables_summary ORDER BY record_count DESC")
            except Exception as e:
                print(f"✗ Failed to create summary table: {str(e)}")

        print("\n" + "=" * 80)
        msg = "Done! Each manufacturer now has its own table with all their models."
        print(msg if not args.dry_run else f"DRY-RUN complete. {msg}")
        print("=" * 80)

    finally:
        try:
            client.close()
        except Exception:
            pass


if __name__ == '__main__':
    main()
