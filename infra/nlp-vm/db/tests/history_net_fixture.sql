\set ON_ERROR_STOP on
DO $$ BEGIN
    IF current_database()<>'history_net_fixture' THEN RAISE EXCEPTION 'Use an isolated fixture database'; END IF;
END $$;
SET search_path=collection,pg_catalog;
\set hist '0c09da69-a0a8-5a9d-9b50-c50060cf82da'
\set day '22222222-0000-0000-0000-000000000001'
INSERT INTO plans(id,kind,scope,state,label,input,owner) VALUES
    (:'hist','history','operation','paused','fixture','{"roster":"history-jra","source":"yahoo","horse_search":"yahoo"}','fixture'),
    (:'day','daily','operation','running','daily','{"horse_search":"yahoo"}','fixture');
UPDATE collection_control SET history_paused=true WHERE singleton;
INSERT INTO route_waits VALUES ('net-news-search','2026-12-10 07:00+09','http_403');
INSERT INTO work_items(plan_id,position,target,state,result)
    SELECT :'hist',n,jsonb_build_object('type','horse','source',s,'name',nm,'horse_id',n::text),st,
           CASE WHEN rs IS NOT NULL THEN jsonb_build_object('route_status',rs) END
    FROM (VALUES (1,'net','既知','done','ok'),(2,'yahoo','別の既知','done','no_matching_links'),
      (3,'net','拒否','failed','http_403'),(4,'yahoo','同名','queued',NULL),(5,'yahoo','同名','queued',NULL),
      (6,'yahoo','空結果','queued',NULL),(7,'yahoo','不適格','queued',NULL)) v(n,s,nm,st,rs);
INSERT INTO work_items(plan_id,position,target,state,result) VALUES
    (:'hist',8,'{"type":"horse_web","source":"yahoo","horse_id":"1","name":"既知"}','done','{"route_status":"ok"}'),
    (:'hist',9,'{"type":"selected_article","source":"search","url":"https://other.invalid/1"}','queued',NULL),
    (:'day',0,'{"type":"horse","horse_id":"5","source":"yahoo"}','queued',NULL);
INSERT INTO observations(family,id,data)
    SELECT 'listings',id,jsonb_build_object('subject',nm,'channel','net/'||nm,'head',head,'status',st,
        'url','https://news.netkeiba.com/?pid=news_search&keyword='||nm,'plan',:'day',
        'observed_at','2026-12-08T00:00:00Z','candidates',cs::jsonb,'navigation',nav::jsonb)
    FROM (VALUES ('observed','同名',true,'ok','[{"url":"https://news.netkeiba.com/a"}]',
                  '["https://news.netkeiba.com/?pid=news_search&page=2"]'),
                 ('empty','空結果',true,'no_matching_links','[]','[]'),
                 ('refused','拒否',true,'http_403','[]','[]'),
                 ('not-a-head','不適格',false,'ok','[]','[]')) v(id,nm,head,st,cs,nav);
\ir ../migrations/007_history_net_search.sql
\ir ../migrations/006_horse_web_search.sql
\ir ../migrations/007_history_net_search.sql
DO $$ DECLARE h uuid:='0c09da69-a0a8-5a9d-9b50-c50060cf82da'; BEGIN
    ASSERT (SELECT input->>'horse_search'='net' AND state='paused' FROM plans WHERE id=h);
    ASSERT (SELECT count(DISTINCT target->>'horse_id') FROM work_items WHERE plan_id=h AND state='done'
        AND result->>'route_status' IN ('ok','no_matching_links') AND target->>'type' IN ('horse','horse_web'))=5;
    ASSERT (SELECT count(*) FROM work_items WHERE plan_id=h AND result->>'reused_listing'='true')=3;
    ASSERT (SELECT count(*) FROM work_items WHERE plan_id=h AND state='queued' AND target->>'type'='horse')=2;
    ASSERT (SELECT count(*) FROM work_items WHERE plan_id=h AND state='queued' AND target->>'source'<>'net')=0;
    ASSERT (SELECT count(*) FROM work_items WHERE plan_id=h AND target->>'type'='listing')=1;
    ASSERT (SELECT count(*) FROM work_items WHERE plan_id=h AND target->>'type'='page')=2;
    ASSERT (SELECT state='failed' AND result->>'route_status'='http_403' FROM work_items WHERE plan_id=h AND position=3);
    ASSERT (SELECT count(*) FROM work_items WHERE plan_id<>h AND state='queued' AND target->>'source'='yahoo')=1;
    ASSERT (SELECT retry_at='2026-12-10 07:00+09' FROM route_waits WHERE source='net-news-search');
END $$;
