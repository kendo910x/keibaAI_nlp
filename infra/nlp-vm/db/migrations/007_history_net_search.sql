\set ON_ERROR_STOP on
BEGIN;
SET LOCAL search_path=collection,pg_catalog;

-- The operator paused only this roster. Daily plans share route waits with it.
CREATE TEMP TABLE switch_roster ON COMMIT DROP AS
    SELECT id FROM plans WHERE id='0c09da69-a0a8-5a9d-9b50-c50060cf82da'
      AND kind='history' AND scope='operation' AND input->>'roster'='history-jra'
      AND input->>'horse_search'='yahoo' FOR UPDATE;
DO $$
BEGIN
    IF EXISTS (SELECT FROM switch_roster) AND (
        NOT EXISTS (SELECT FROM collection_control WHERE singleton AND (history_paused OR all_paused))
        OR EXISTS (SELECT FROM plans JOIN switch_roster USING(id) WHERE state<>'paused')
        OR EXISTS (SELECT FROM work_items w JOIN switch_roster p ON p.id=w.plan_id WHERE w.state='working')
    ) THEN RAISE EXCEPTION 'Pause the historical roster at a work boundary before switching'; END IF;
END $$;

-- Preserve every old position and its evidence. Only successful heads discharge a horse.
CREATE TEMP TABLE remaining_horses ON COMMIT DROP AS
    WITH roster AS (
        SELECT DISTINCT ON (w.target->>'horse_id') w.plan_id,w.position,w.target
        FROM work_items w JOIN switch_roster p ON p.id=w.plan_id
        WHERE w.target->>'type'='horse' AND w.target ? 'horse_id'
        ORDER BY w.target->>'horse_id',w.position
    ), completed AS (
        SELECT DISTINCT w.target->>'horse_id' AS horse_id
        FROM work_items w JOIN switch_roster p ON p.id=w.plan_id
        WHERE w.target->>'type' IN ('horse','horse_web') AND w.target->>'source' IN ('net','yahoo')
          AND w.state='done' AND w.result->>'route_status' IN ('ok','no_matching_links')
    )
    SELECT r.* FROM roster r WHERE NOT EXISTS
        (SELECT FROM completed d WHERE d.horse_id=r.target->>'horse_id');

CREATE TEMP TABLE reuse_heads ON COMMIT DROP AS
    SELECT DISTINCT ON (o.data->>'subject') o.data->>'subject' AS name,o.id,o.data
    FROM observations o JOIN (SELECT DISTINCT target->>'name' AS name FROM remaining_horses) r
      ON r.name=o.data->>'subject'
    WHERE o.family='listings' AND o.data->>'channel'='net/'||r.name AND o.data->>'head'='true'
      AND o.data->>'url' LIKE 'https://news.netkeiba.com/?pid=news_search&keyword=%'
      AND o.data->>'status' IN ('ok','no_matching_links')
    ORDER BY o.data->>'subject',o.data->>'observed_at' DESC NULLS LAST,o.id DESC;

UPDATE work_items w SET state='superseded'
    FROM switch_roster p WHERE w.plan_id=p.id AND w.state='queued'
    AND w.target->>'source' IS DISTINCT FROM 'net'
    AND NOT (w.target->>'type'='selected_article' AND
             coalesce(w.target->>'url','') LIKE 'https://news.netkeiba.com/%');

WITH tails AS (SELECT w.plan_id,max(w.position) AS tail FROM work_items w
               JOIN switch_roster p ON p.id=w.plan_id GROUP BY w.plan_id)
INSERT INTO work_items(plan_id,position,target,state,result)
    SELECT r.plan_id,t.tail+row_number() OVER(ORDER BY r.position),
        (r.target-'queue_key'-'decision'-'previous_position') || jsonb_build_object(
            'source','net','queue_key','history-net/'||(r.target->>'horse_id')),
        CASE WHEN h.id IS NULL THEN 'queued' ELSE 'done' END,
        CASE WHEN h.id IS NOT NULL THEN jsonb_build_object('route_status',h.data->>'status',
            'observations',jsonb_build_array(h.id),'candidate_count',jsonb_array_length(h.data->'candidates'),
            'reused_listing',true,'listing_observed_at',h.data->>'observed_at') END
    FROM remaining_horses r JOIN tails t USING(plan_id) LEFT JOIN reuse_heads h ON h.name=r.target->>'name';

-- Follow saved candidates and the actual forward link. An existing plan's successful
-- or pending slice already owns the same candidates. A historical page can go deeper
-- than its daily counterpart, which stops after reaching the prior daily frontier.
WITH context AS (
    SELECT r.plan_id,r.position,r.target-'queue_key'-'type'-'decision'-'previous_position' ||
        '{"source":"net"}'::jsonb AS base,h.id,h.data FROM remaining_horses r
        JOIN reuse_heads h ON h.name=r.target->>'name'
), follow AS (
    SELECT x.plan_id,x.position,x.base || jsonb_build_object('type','listing','listing_id',x.id,
        'offset',0,'count',jsonb_array_length(x.data->'candidates'),'limit',8,'queue_key','slice/'||x.id||'/0') AS target
    FROM context x WHERE jsonb_array_length(x.data->'candidates')>0 AND NOT EXISTS (
        SELECT FROM work_items w WHERE w.plan_id=(x.data->>'plan')::uuid AND w.target ? 'queue_key'
          AND w.target->>'queue_key'='slice/'||x.id||'/0' AND w.state IN ('queued','working','done'))
    UNION ALL
    SELECT x.plan_id,x.position,x.base || jsonb_build_object('type','page','url',x.data->'navigation'->>0,
        'queue_key','reused-page/'||x.id||'/'||(x.base->>'horse_id')) FROM context x
    WHERE x.data->'navigation'->>0 LIKE 'https://news.netkeiba.com/%' AND NOT EXISTS (
        SELECT FROM work_items w WHERE w.plan_id=x.plan_id AND w.target->>'type'='page'
          AND w.target->>'horse_id'=x.base->>'horse_id' AND w.target->>'url'=x.data->'navigation'->>0)
), unique_targets AS (
    SELECT DISTINCT ON (plan_id,target->>'queue_key') * FROM follow ORDER BY plan_id,target->>'queue_key',position
), tails AS (
    SELECT w.plan_id,max(w.position) AS tail FROM work_items w JOIN switch_roster p ON p.id=w.plan_id GROUP BY w.plan_id
)
INSERT INTO work_items(plan_id,position,target)
    SELECT f.plan_id,t.tail+row_number() OVER(ORDER BY f.position,f.target->>'queue_key'),f.target
    FROM unique_targets f JOIN tails t USING(plan_id) ON CONFLICT DO NOTHING;

UPDATE plans p SET input=p.input || '{"source":"net","horse_search":"net","media":[],
    "history_search_deadline":"2026-12-16T19:32:00+09:00"}'::jsonb,updated_at=now()
    FROM switch_roster q WHERE p.id=q.id;
COMMIT;
