from retail_agent.domain.policy import AllBrands, Brands

CATALOG = "bigquery-public-data"
DATASET = "thelook_ecommerce"

VISIBLE_COLUMNS: dict[str, tuple[str, ...]] = {
    "orders": (
        "order_id",
        "user_id",
        "status",
        "gender",
        "created_at",
        "returned_at",
        "shipped_at",
        "delivered_at",
        "num_of_item",
    ),
    "order_items": (
        "id",
        "order_id",
        "user_id",
        "product_id",
        "inventory_item_id",
        "status",
        "created_at",
        "shipped_at",
        "delivered_at",
        "returned_at",
        "sale_price",
    ),
    "products": (
        "id",
        "cost",
        "category",
        "name",
        "brand",
        "retail_price",
        "department",
        "sku",
        "distribution_center_id",
    ),
    "users": (
        "id",
        "age",
        "gender",
        "city",
        "state",
        "country",
        "traffic_source",
        "created_at",
    ),
}

DATASET_TABLES = frozenset(f"{CATALOG}.{DATASET}.{table}" for table in VISIBLE_COLUMNS)

PII_COLUMNS = frozenset(
    {
        "first_name",
        "last_name",
        "email",
        "street_address",
        "postal_code",
        "latitude",
        "longitude",
        "user_geom",
    }
)

# orders.num_of_item counts items of every brand in the order.
HIDDEN_FROM_BRAND_SCOPE = frozenset({"num_of_item"})


def visible_columns(table: str, scope: AllBrands | Brands) -> tuple[str, ...]:
    columns = VISIBLE_COLUMNS[table]
    if isinstance(scope, AllBrands):
        return columns
    return tuple(column for column in columns if column not in HIDDEN_FROM_BRAND_SCOPE)
