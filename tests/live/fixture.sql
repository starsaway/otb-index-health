-- otb-index-health 真实集群测试夹具
-- 在独立数据库 otb_ih_demo 中构造每一类问题，每类一张表，互不干扰。
-- 注意：课程实验集群把 autovacuum_analyze_scale_factor 设为 0.0001、naptime 1min，
-- 改动后约 1 分钟内就会被自动 analyze。为了让“统计信息缺失/过期”场景稳定可复现，
-- 统计信息类的表都用表级参数 autovacuum_enabled = false 关闭自动 analyze。
-- 另外，V5.21.8 上同一会话写入后紧接着 ANALYZE 会把 DN 上的写入计数重复累加一次
-- （n_live_tup、n_mod_since_analyze 偏大），所以每个 ANALYZE 前都用 \c 换一个新会话。
-- 用法：psql -d postgres -c 'create database otb_ih_demo'; psql -d otb_ih_demo -f tests/live/fixture.sql
\set ON_ERROR_STOP off

-- 1. 健康对照表：分片均匀、索引都被使用、统计信息新鲜
drop table if exists ih_healthy cascade;
create table ih_healthy(id bigint not null, buyer_id bigint not null, amount numeric(10,2), primary key (buyer_id, id))
  distribute by shard(buyer_id);
insert into ih_healthy select g, g % 2000, g % 997 from generate_series(1, 20000) g;
\c
analyze ih_healthy;

-- 2. INVALID 索引：CREATE UNIQUE INDEX CONCURRENTLY 遇到重复值失败后残留
drop table if exists ih_invalid cascade;
create table ih_invalid(id bigint not null, k int not null, v int not null, primary key (k, id)) distribute by shard(k);
insert into ih_invalid select g, g % 100, g % 3 from generate_series(1, 6000) g;
\c
analyze ih_invalid;
create unique index concurrently ih_invalid_k_v_uk on ih_invalid(k, v);   -- 预期失败：duplicate key

-- 3. 冗余索引：与主键列集合相同的唯一索引；前缀被覆盖的普通索引；完全相同的两个索引
drop table if exists ih_redundant cascade;
create table ih_redundant(order_id bigint not null, buyer_id bigint not null, seller_id bigint not null,
                          ctime timestamp not null default now(), primary key (buyer_id, order_id))
  distribute by shard(buyer_id);
insert into ih_redundant select g, g % 3000, g % 50, timestamp '2026-11-01' + g * interval '1 minute'
  from generate_series(1, 60000) g;
create index ih_redundant_buyer on ih_redundant(buyer_id);                -- (buyer_id) 是主键 (buyer_id, order_id) 的前缀
create index ih_redundant_seller_a on ih_redundant(seller_id, ctime);
create index ih_redundant_seller_b on ih_redundant(seller_id, ctime);     -- 与 seller_a 完全相同
-- 反例：键相同但排序规则不同，不应判冗余
alter table ih_redundant add column remark varchar(32) default 'x';
create index ih_redundant_remark on ih_redundant(remark);
create index ih_redundant_remark_c on ih_redundant(remark collate "C");
-- 反例：键相同但谓词不同，不应判冗余
create index ih_redundant_seller_part on ih_redundant(seller_id, ctime) where seller_id < 5;
\c
analyze ih_redundant;

-- 4. 单表索引过多（> 6）
drop table if exists ih_many cascade;
create table ih_many(id bigint not null, a int, b int, c int, d int, e int, f int, g int, primary key (id))
  distribute by shard(id);
insert into ih_many select x, x%7, x%11, x%13, x%17, x%19, x%23, x%29 from generate_series(1, 5000) x;
create index ih_many_a on ih_many(a);
create index ih_many_b on ih_many(b);
create index ih_many_c on ih_many(c);
create index ih_many_d on ih_many(d);
create index ih_many_e on ih_many(e);
create index ih_many_f on ih_many(f);
create index ih_many_g on ih_many(g);
\c
analyze ih_many;

-- 5. 统计信息缺失：建表时 analyze 过空表，随后灌数从未再 analyze
drop table if exists ih_nostats cascade;
create table ih_nostats(id bigint not null, status char(1), primary key (id))
  with (autovacuum_enabled = false) distribute by shard(id);
insert into ih_nostats select g, (g % 2)::text from generate_series(1, 200000) g;

-- 6. TRUNCATE 后重新装数：reltuples 被重置为 -1，旧的列统计信息（50/50 分布）仍在
drop table if exists ih_truncated cascade;
create table ih_truncated(id bigint not null, status char(1), primary key (id))
  with (autovacuum_enabled = false) distribute by shard(id);
insert into ih_truncated select g, (g % 2)::text from generate_series(1, 100000) g;
create index ih_truncated_status on ih_truncated(status);
\c
analyze ih_truncated;
truncate ih_truncated;
insert into ih_truncated select g, case when g % 100 = 0 then '0' else '1' end from generate_series(1, 100000) g;
-- CREATE INDEX 会把 reltuples 刷新成真实行数，掩盖“TRUNCATE 后未 ANALYZE”的现场，所以索引放在 TRUNCATE 之前建


-- 7. 统计信息过期：analyze 之后又大量修改
drop table if exists ih_stale cascade;
create table ih_stale(id bigint not null, v int, primary key (id))
  with (autovacuum_enabled = false) distribute by shard(id);
insert into ih_stale select g, 0 from generate_series(1, 50000) g;
\c
analyze ih_stale;
update ih_stale set v = 1 where id % 2 = 0;

-- 让健康表的索引被扫描（使 unused-index 不对它误报）
set enable_seqscan = off;
select count(*) from ih_healthy where buyer_id = 7;
select count(*) from ih_redundant where buyer_id = 7 and order_id = 7;
select count(*) from ih_redundant where seller_id = 3 and ctime > '2026-11-02';
reset enable_seqscan;
