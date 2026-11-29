-- Consultas de diagnóstico/verificación de la ingesta Gmail. Solo lectura.
-- No seleccionan columnas de tokens/secretos.

-- 1. Estado de cuentas y fuentes de etiqueta
select a.email, a.status, a.import_from, a.last_success_at, a.last_error_code, a.consecutive_failures,
       s.query, s.backfill_complete, s.backfill_pages, s.listed_total
from gmail_accounts a left join gmail_scan_state s on s.account_id = a.id;

select a.email, l.label_name, l.label_id, l.business_id, l.import_from, l.last_success_at, l.last_error_code
from gmail_label_sources l join gmail_accounts a on a.id = l.account_id order by 1, 2;

-- 2. Adjuntos por estado/detección
select a.email, i.status, i.detection, i.skip_reason, count(*)
from gmail_ingest_items i join gmail_accounts a on a.id = i.account_id
group by 1,2,3,4 order by 1, 5 desc;

-- 2b. Adjuntos por etiqueta (snapshot de gmail_label_ids)
select a.email, lbl, i.status, count(*)
from gmail_ingest_items i join gmail_accounts a on a.id = i.account_id,
     unnest(coalesce(i.gmail_label_ids, array['(sin)'])) lbl
where a.email = 'bodegalaesquina78@gmail.com'
group by 1,2,3 order by 2,3;

-- 3. Duplicados globales en facturas vivas (todas las fuentes)
with inv as (select * from purchase_invoices where deleted_at is null)
select 'sha256' clave, count(*) grupos, sum(n) filas, sum(nconf) confirmadas
from (select file_sha256, count(*) n, count(*) filter (where status='confirmed') nconf
      from inv where file_sha256 is not null group by 1 having count(*) > 1) x
union all
select 'prov+num+total+fecha', count(*), sum(n), sum(nconf)
from (select supplier_id, lower(regexp_replace(invoice_number,'\s','','g')), total_cents, invoice_date,
             count(*) n, count(*) filter (where status='confirmed') nconf
      from inv where invoice_number is not null and supplier_id is not null
      group by 1,2,3,4 having count(*) > 1) x
union all
select 'nif+num+total', count(*), sum(n), sum(nconf)
from (select upper(regexp_replace(supplier_tax_id_extracted,'[^A-Za-z0-9]','','g')),
             lower(regexp_replace(invoice_number,'\s','','g')), total_cents,
             count(*) n, count(*) filter (where status='confirmed') nconf
      from inv where invoice_number is not null and supplier_tax_id_extracted is not null
      group by 1,2,3 having count(*) > 1) x
union all
select 'gmail msg+parte -> >1 factura', count(*), sum(n), null
from (select account_id, gmail_message_id, attachment_part_id, count(distinct invoice_id) n
      from gmail_ingest_items where invoice_id is not null group by 1,2,3
      having count(distinct invoice_id) > 1) x;

-- 4. Proveedor asignado vs dominio del remitente (facturas de Gmail)
with g as (select distinct on (invoice_id) invoice_id, lower(split_part(sender_email,'@',2)) dom
           from gmail_ingest_items where invoice_id is not null)
select s.name, count(*) n, count(distinct g.dom) dominios, string_agg(distinct g.dom, ', ') doms
from g join purchase_invoices p on p.id = g.invoice_id and p.deleted_at is null
left join suppliers s on s.id = p.supplier_id
group by 1 order by 3 desc, 2 desc;

-- 5. Salud del cron (job 4) y respuesta HTTP real
select status, count(*), max(start_time)
from cron.job_run_details where jobid = 4 and start_time > now() - interval '7 days' group by 1;

select status_code, count(*), max(created)
from net._http_response where created > now() - interval '1 day' group by 1;

-- 6. Idempotencia: filas nuevas entre dos ejecuciones (lanzar antes y después)
select (select count(*) from gmail_ingest_items) items,
       (select count(*) from purchase_invoices where deleted_at is null) facturas_vivas,
       now();
