-- One row per revenue order. An order with several categories takes the category of its
-- most expensive item, so category totals differ from q02 (which is item level).
WITH ranked AS (
    SELECT s.*,
           ROW_NUMBER() OVER (PARTITION BY order_id ORDER BY price DESC, order_item_id) AS rn,
           SUM(price) OVER (PARTITION BY order_id) AS order_price,
           SUM(freight_value) OVER (PARTITION BY order_id) AS order_freight
    FROM v_sales s
)
SELECT s.order_id,
       CAST(s.order_purchase_timestamp AS DATE) AS purchase_date,
       s.customer_unique_id,
       s.customer_state AS state,
       s.category,
       s.order_price AS price,
       s.order_freight AS freight,
       s.delivery_days,
       CAST(s.is_late AS INTEGER) AS late_flag,
       r.review_score
FROM ranked s
LEFT JOIN v_reviews_clean r ON r.order_id = s.order_id
WHERE s.rn = 1
ORDER BY purchase_date, s.order_id
