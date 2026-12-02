-- One query per line. Each runs on the restored copy, never on the source, and must return true.
select count(*) > 0 from customers
select count(*) = 0 from orders o where not exists (select 1 from customers c where c.id = o.customer_id)
select max(created_at) > now() - interval '2 days' from orders
