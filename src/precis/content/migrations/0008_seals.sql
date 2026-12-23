-- A seal names a memory and pins its existing record hash.
INSERT INTO core.type(slug,code,module,history,purge,derive,parents)
VALUES ('seal','sl','memory',false,false,'{}','{}') ON CONFLICT(slug) DO NOTHING;
INSERT INTO core.link_type(slug,single,src_types,dst_types)
VALUES ('seals',true,ARRAY['seal'],ARRAY['memory']) ON CONFLICT(slug) DO NOTHING;
DO $$
BEGIN
 IF NOT EXISTS (SELECT FROM core.type WHERE slug='seal' AND code='sl' AND NOT history AND NOT purge
                 AND derive='{}' AND parents='{}')
 OR NOT EXISTS (SELECT FROM core.link_type WHERE slug='seals' AND single AND NOT symmetrical AND inverse IS NULL
                AND src_types=ARRAY['seal'] AND dst_types=ARRAY['memory'])
 THEN RAISE EXCEPTION 'Conflicting seal registry entry'; END IF;
END $$;
