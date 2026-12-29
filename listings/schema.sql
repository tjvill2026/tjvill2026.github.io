-- ============================================================================
-- 더조은부동산 매물장 공유판 (thejoeun) Supabase 스키마 · RLS · Storage
-- 프로젝트: thejoeun / ref vvmvyxkippmjuafhtdwu / Northeast Asia (Seoul) ap-northeast-2
-- 작성: 2026-12-28 (확정 조건 반영)
-- 실행: Supabase Dashboard → SQL Editor → New query → 전체 붙여넣기 → Run
-- 원칙:
--   · anon 완전 차단 (정책 없음 + 권한 회수)
--   · 활성 직원(is_active = true)만 listings/customers 읽기·쓰기
--   · 퇴사자는 is_active = false 즉시 모든 읽기·쓰기·업로드 차단
--   · CSV 백업(export_listings_csv)은 can_export = true 활성 직원만
--   · 일반 직원은 자기 role/is_active/can_export 변경 불가 (BEFORE UPDATE 트리거)
--   · 프런트엔드는 Publishable Key + RLS 만 사용 (service_role 금지)
-- ============================================================================

-- ---------------------------------------------------------------------------
-- 0. 공통 함수
-- ---------------------------------------------------------------------------
create or replace function public.set_updated_at()
returns trigger
language plpgsql
set search_path = public
as $$
begin
  new.updated_at = now();
  return new;
end;
$$;

-- ---------------------------------------------------------------------------
-- 1. staff_profiles — 직원 계정 프로필/권한
-- ---------------------------------------------------------------------------
create table if not exists public.staff_profiles (
  id uuid primary key references auth.users(id) on delete cascade,
  email text,
  name text not null default '',
  role text not null default 'staff' check (role in ('admin', 'manager', 'staff')),
  is_active boolean not null default true,
  can_export boolean not null default false,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

comment on table public.staff_profiles is '더조은부동산 매물장 공유판 직원 프로필 — role: admin(대표)/manager(백업 허용)/staff, is_active=false 즉시 차단, can_export=true 만 CSV 백업';
comment on column public.staff_profiles.is_active is 'false 로 바꾸는 즉시 모든 RLS(읽기/쓰기/업로드/백업) 차단';
comment on column public.staff_profiles.can_export is 'CSV/엑셀 백업(export_listings_csv) 허용 여부 — 대표(admin)·매니저(manager) 중 지정된 직원만 true';

-- auth.users 에 새 계정이 생기면 프로필 자동 생성 (기본: staff, 활성, 백업 불가)
create or replace function public.handle_new_staff()
returns trigger
language plpgsql
security definer
set search_path = public
as $$
begin
  insert into public.staff_profiles (id, email, name, role, is_active, can_export)
  values (
    new.id,
    new.email,
    coalesce(nullif(new.raw_user_meta_data->>'name', ''), split_part(coalesce(new.email, ''), '@', 1)),
    'staff',
    true,
    false
  )
  on conflict (id) do nothing;
  return new;
end;
$$;

drop trigger if exists on_auth_user_created_staff on auth.users;
create trigger on_auth_user_created_staff
  after insert on auth.users
  for each row execute function public.handle_new_staff();

-- updated_at 자동 갱신 + 일반 직원의 권한 상승 방지
create or replace function public.guard_staff_profile()
returns trigger
language plpgsql
security definer
set search_path = public
as $$
begin
  new.updated_at = now();

  -- SQL Editor(postgres) · service_role(auth.uid() is null) 는 통과.
  -- 로그인한 일반 직원(auth.uid() not null)이 관리자가 아니면 권한 관련 열 변경 차단.
  if auth.uid() is not null and not public.is_admin_staff() then
    if new.role is distinct from old.role
       or new.is_active is distinct from old.is_active
       or new.can_export is distinct from old.can_export
       or new.email is distinct from old.email
       or new.id is distinct from old.id then
      raise exception 'STAFF_PROFILE_FORBIDDEN: role / is_active / can_export 는 관리자만 변경할 수 있습니다.'
        using errcode = '42501';
    end if;
  end if;
  return new;
end;
$$;

drop trigger if exists trg_staff_profiles_guard on public.staff_profiles;
create trigger trg_staff_profiles_guard
  before update on public.staff_profiles
  for each row execute function public.guard_staff_profile();

-- ---------------------------------------------------------------------------
-- 2. listings — 매물장 (접수카드 v7 19항목 + 상태 + 좌표 + 메모 + 담당자 + 광고동의 + 공개여부 + 사진 배열)
-- ---------------------------------------------------------------------------
create table if not exists public.listings (
  id text primary key,

  -- 1. 기본 인적사항 및 소유자 관계
  name text not null default '',               -- 의뢰인 성명
  phone text not null default '',              -- 연락처
  co_agency text not null default '',          -- 🤝 타사 · 상호 (빈 값 = 자사 직접접수)
  owner_relation text not null default '',     -- 소유자 관계 (본인/가족친척/대리인/임차인)
  landlord_phone text not null default '',     -- 집주인 연락처

  -- 2. 물건 위치 및 희망 거래 조건
  address text not null default '',            -- 주소(동·호수)
  sido text not null default '',
  sigungu text not null default '',
  region_dong text not null default '',
  dong text not null default '',               -- 동
  ho text not null default '',                 -- 호
  rooms text not null default '',              -- 방 개수
  baths text not null default '',              -- 욕실 개수
  balconies text not null default '',          -- 발코니 개수
  parking text not null default '',            -- 주차 가능/불가
  parking_count text not null default '',      -- 주차 대수
  building_type text not null default '',
  building_etc text not null default '',
  deal_type text not null default '',          -- 분양/매매/전세/월세(반전세)
  sale_price text not null default '',         -- 매매 희망가
  deposit text not null default '',            -- 임대차 보증금
  monthly text not null default '',            -- 월세
  premium text not null default '',            -- 권리금
  loan text not null default '',               -- 융자/기존보증금 있음/없음
  loan_amount text not null default '',        -- 융자/기존보증금 금액
  move_date text not null default '',          -- 이사(잔금) 희망일
  move_nego boolean not null default false,    -- 협의가능
  current_status text not null default '',     -- 공실/주인거주/세입자거주
  visit_type text not null default '',         -- 현장 방문
  visit_memo text not null default '',

  -- 3. 관리비 및 집 상태·옵션
  fee text not null default '',                -- 월평균 관리비
  fee_none boolean not null default false,     -- 관리비 별도 없음
  fee_includes jsonb not null default '[]'::jsonb, -- 포함항목 배열
  fee_include_etc text not null default '',
  elevator text not null default '',
  heating text not null default '',
  direction text not null default '',
  direction_basis text not null default '',
  repair text not null default '',             -- 수리·누수 특이사항
  repair_memo text not null default '',
  options jsonb not null default '[]'::jsonb,  -- 포함 옵션 배열
  option_etc text not null default '',

  -- 4. 광고 및 공동중개 동의
  photo_consent text not null default '',      -- 내부 사진촬영 동의함/동의안함
  co_broker text not null default '',          -- 타 부동산 공동중개 동의함/동의안함
  carrier text not null default '',            -- 통신사

  -- 5. 의뢰 확인 및 서명
  written_date text not null default '',       -- 작성일
  sign_name text not null default '',          -- 서명 성명
  agent text not null default '',              -- 담당자

  -- 내부 관리
  memo text not null default '',               -- 여백 손글씨 메모
  office_memo text not null default '',        -- 📝 확인 메모
  office_memo_updated_at timestamptz,
  is_new_build boolean not null default false, -- 신축첫입주

  -- 상태 (deleted = 숨김 보관 · 복구 가능)
  status text not null default 'active' check (status in ('active', 'done', 'deleted')),
  deal_done_at timestamptz,                    -- 거래완료 처리 시각
  needs_check boolean not null default false,  -- ⚠ 확인 필요
  check_note text not null default '',
  check_fields jsonb not null default '[]'::jsonb,
  check_items jsonb not null default '[]'::jsonb,
  checked_at timestamptz,
  dup_of_id text,                              -- 중복 의심 기준 매물 id
  dup_kind text,                               -- active | done | deleted
  dup_note text,

  -- 위치 (지도·내비)
  geocoded_addr text not null default '',
  geocode_text text not null default '',
  geocoded_at timestamptz,
  lat double precision,
  lng double precision,

  -- 공개 홈페이지 자동 연동 대비 (지금은 내부 비공개 업무판만)
  ad_consent boolean not null default false,   -- 인터넷 광고 동의함 → true
  is_public boolean not null default false,    -- 공식 홈페이지 공개 여부

  -- 사진 (Supabase Storage listing-photos 버킷 · private)
  photos jsonb not null default '[]'::jsonb,   -- 현장사진 배열 [{path,name,size,uploaded_at}]
  card_photo text,                             -- 접수카드 원본 사진 Storage path
  usage_logs jsonb not null default '[]'::jsonb, -- 광고·사용 이력

  -- 기존 미니앱 원본 전체 보존 (이관 손실 방지)
  legacy jsonb,

  created_by uuid references auth.users(id) on delete set null default auth.uid(),
  updated_by uuid references auth.users(id) on delete set null default auth.uid(),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

comment on table public.listings is '더조은부동산 매물장 공유판 매물 (접수카드 v7 19항목 + 상태 + 좌표 + 메모 + 담당자 + 광고동의 + 공개여부 + 사진 배열 + deleted 숨김 보관)';
comment on column public.listings.status is 'active(진행중) / done(거래완료) / deleted(삭제 숨김·복구 가능)';
comment on column public.listings.ad_consent is '인터넷 광고 동의함 → true (홈페이지 자동 연동 대비)';
comment on column public.listings.is_public is '공식 홈페이지 공개 여부 (추후 자동 연동용, 지금은 항상 false)';

create index if not exists idx_listings_status on public.listings (status);
create index if not exists idx_listings_agent on public.listings (agent);
create index if not exists idx_listings_updated_at on public.listings (updated_at desc);
create index if not exists idx_listings_sigungu on public.listings (sigungu);
create index if not exists idx_listings_created_at on public.listings (created_at desc);

create or replace function public.set_listing_meta()
returns trigger
language plpgsql
set search_path = public
as $$
begin
  new.updated_at = now();
  if auth.uid() is not null then
    new.updated_by = auth.uid();
  end if;
  return new;
end;
$$;

drop trigger if exists trg_listings_updated_at on public.listings;
create trigger trg_listings_updated_at
  before update on public.listings
  for each row execute function public.set_listing_meta();

-- ---------------------------------------------------------------------------
-- 3. customers — 향후 고객관리판(부동산·보험·집라인) 통합 대비
-- ---------------------------------------------------------------------------
create table if not exists public.customers (
  id uuid primary key default gen_random_uuid(),
  name text not null default '',
  phone text not null default '',
  email text not null default '',
  kind text not null default 'real_estate' check (kind in ('real_estate', 'insurance', 'jipline', 'etc')),
  stage text not null default '',              -- 1차 미팅 / 2차 미팅 / 계약 ...
  source text not null default '',             -- 유입 경로
  interest text not null default '',           -- 관심 지역/물건/상품
  memo text not null default '',
  listing_id text references public.listings(id) on delete set null,
  ad_consent boolean not null default false,
  is_active boolean not null default true,
  created_by uuid references auth.users(id) on delete set null default auth.uid(),
  updated_by uuid references auth.users(id) on delete set null default auth.uid(),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

comment on table public.customers is '향후 고객관리판 통합 대비 고객 테이블 (지금은 구조만 준비)';

create index if not exists idx_customers_phone on public.customers (phone);
create index if not exists idx_customers_kind on public.customers (kind);

-- 3-1. 고객관리판(미니앱 3종) 이관용 추가 열 (2026-12-28 · 추가만 함 — 기존 열·데이터 무변경)
alter table public.customers
  add column if not exists owner text not null default '',
  add column if not exists crm_kind text not null default '',
  add column if not exists gender text not null default '',
  add column if not exists age_group text not null default '',
  add column if not exists deal_type text not null default '',
  add column if not exists property_types jsonb not null default '[]'::jsonb,
  add column if not exists property_type_etc text not null default '',
  add column if not exists budget text not null default '',
  add column if not exists rooms text not null default '',
  add column if not exists move_in text not null default '',
  add column if not exists etc text not null default '',
  add column if not exists next_contact text not null default '',
  add column if not exists next_contact_time text not null default '',
  add column if not exists call_status text not null default '',
  add column if not exists call_checked_at text not null default '',
  add column if not exists memos jsonb not null default '[]'::jsonb,
  add column if not exists meetings jsonb not null default '[]'::jsonb,
  add column if not exists contract jsonb,
  add column if not exists is_new boolean not null default false,
  add column if not exists source_app text not null default '',
  add column if not exists legacy_id text not null default '';
create unique index if not exists idx_customers_source_legacy on public.customers (source_app, legacy_id) where legacy_id <> '';
create index if not exists idx_customers_owner on public.customers (owner);
comment on column public.customers.owner is '담당자(대표·직원)';
comment on column public.customers.crm_kind is '고객 구분(매수·전세·월세·임대·매도) — kind 는 real_estate 고정';
comment on column public.customers.stage is '진행 상태(신규·상담중·집보여줌·계약진행·보류·계약완료)';
comment on column public.customers.source_app is '원본 미니앱(thejoeun_board/crm_cho_jungwoo/crm_lee_taewon/web) — 중복 방지 키';

drop trigger if exists trg_customers_updated_at on public.customers;
create trigger trg_customers_updated_at
  before update on public.customers
  for each row execute function public.set_updated_at();

-- ---------------------------------------------------------------------------
-- 4. 권한 헬퍼 함수 (SECURITY DEFINER · SET search_path = public)
-- ---------------------------------------------------------------------------
create or replace function public.is_active_staff()
returns boolean
language sql
stable
security definer
set search_path = public
as $$
  select exists (
    select 1
    from public.staff_profiles p
    where p.id = auth.uid()
      and p.is_active = true
  );
$$;

create or replace function public.is_admin_staff()
returns boolean
language sql
stable
security definer
set search_path = public
as $$
  select exists (
    select 1
    from public.staff_profiles p
    where p.id = auth.uid()
      and p.is_active = true
      and p.role = 'admin'
  );
$$;

create or replace function public.can_export_data()
returns boolean
language sql
stable
security definer
set search_path = public
as $$
  select exists (
    select 1
    from public.staff_profiles p
    where p.id = auth.uid()
      and p.is_active = true
      and p.can_export = true
  );
$$;

-- ---------------------------------------------------------------------------
-- 5. 테이블 권한 + RLS 정책
--    · anon: 완전 차단 (권한 회수 + 정책 없음)
--    · authenticated: active 직원만 통과하는 정책
-- ---------------------------------------------------------------------------
alter table public.staff_profiles enable row level security;
alter table public.listings enable row level security;
alter table public.customers enable row level security;

revoke all on table public.staff_profiles from anon;
revoke all on table public.listings from anon;
revoke all on table public.customers from anon;
revoke all on table public.staff_profiles from public;
revoke all on table public.listings from public;
revoke all on table public.customers from public;

grant usage on schema public to authenticated;
grant select, insert, update, delete on table public.staff_profiles to authenticated;
grant select, insert, update, delete on table public.listings to authenticated;
grant select, insert, update, delete on table public.customers to authenticated;

-- 5-1. staff_profiles
drop policy if exists "staff_profiles_select_own_or_admin" on public.staff_profiles;
create policy "staff_profiles_select_own_or_admin"
  on public.staff_profiles
  for select
  to authenticated
  using (id = auth.uid() or public.is_admin_staff());

drop policy if exists "staff_profiles_update_admin" on public.staff_profiles;
create policy "staff_profiles_update_admin"
  on public.staff_profiles
  for update
  to authenticated
  using (public.is_admin_staff())
  with check (public.is_admin_staff());

-- (INSERT/DELETE 정책 없음 → 프로필 생성은 auth.users 트리거(SECURITY DEFINER)만, 삭제는 계정 삭제 시 cascade)

-- 5-2. listings
drop policy if exists "listings_select_active_staff" on public.listings;
create policy "listings_select_active_staff"
  on public.listings
  for select
  to authenticated
  using (public.is_active_staff());

drop policy if exists "listings_insert_active_staff" on public.listings;
create policy "listings_insert_active_staff"
  on public.listings
  for insert
  to authenticated
  with check (public.is_active_staff());

drop policy if exists "listings_update_active_staff" on public.listings;
create policy "listings_update_active_staff"
  on public.listings
  for update
  to authenticated
  using (public.is_active_staff())
  with check (public.is_active_staff());

-- 물리 DELETE 는 관리자만 (일반 삭제는 status = 'deleted' 소프트 삭제로 대체)
drop policy if exists "listings_delete_admin_only" on public.listings;
create policy "listings_delete_admin_only"
  on public.listings
  for delete
  to authenticated
  using (public.is_admin_staff());

-- 5-3. customers — 본인 전용 RLS (2026-12-29 교체)
--   · admin(박흠영): 전체 조회·수정·등록·물리삭제
--   · manager/staff(이태원·조정우): owner = 본인 이름인 고객만 조회·수정·등록
--     (남의 고객 조회/수정 0건, 본인 고객의 owner 를 남 이름으로 바꾸는 것도 WITH CHECK 차단)
create or replace function public.current_staff_name()
returns text
language sql
stable
security definer
set search_path = public
as $$
  select p.name
  from public.staff_profiles p
  where p.id = auth.uid()
    and p.is_active = true
  limit 1;
$$;
revoke all on function public.current_staff_name() from public;
revoke all on function public.current_staff_name() from anon;
grant execute on function public.current_staff_name() to authenticated;

drop policy if exists "customers_select_active_staff" on public.customers;
drop policy if exists "customers_insert_active_staff" on public.customers;
drop policy if exists "customers_update_active_staff" on public.customers;
drop policy if exists "customers_delete_admin_only" on public.customers;
create policy "customers_select_admin_or_own"
  on public.customers
  for select
  to authenticated
  using (public.is_admin_staff() or (public.is_active_staff() and owner = public.current_staff_name()));

create policy "customers_insert_admin_or_own"
  on public.customers
  for insert
  to authenticated
  with check (public.is_admin_staff() or (public.is_active_staff() and owner = public.current_staff_name()));

create policy "customers_update_admin_or_own"
  on public.customers
  for update
  to authenticated
  using (public.is_admin_staff() or (public.is_active_staff() and owner = public.current_staff_name()))
  with check (public.is_admin_staff() or (public.is_active_staff() and owner = public.current_staff_name()));

create policy "customers_delete_admin_only"
  on public.customers
  for delete
  to authenticated
  using (public.is_admin_staff());

-- ---------------------------------------------------------------------------
-- 6. CSV 백업 RPC — can_export_data() 통과 시에만 (staff 는 EXPORT_FORBIDDEN)
-- ---------------------------------------------------------------------------
create or replace function public.csv_escape(v text)
returns text
language sql
immutable
as $$
  select case
    when v is null or v = '' then ''
    when v ~ E'[",\n\r]' then '"' || replace(v, '"', '""') || '"'
    else v
  end;
$$;

create or replace function public.export_listings_csv()
returns text
language plpgsql
security definer
set search_path = public
as $$
declare
  v_head text;
  v_rows text;
begin
  if not public.can_export_data() then
    raise exception 'EXPORT_FORBIDDEN' using errcode = '42501';
  end if;

  v_head := array_to_string(array[
    '상태', '작성일', '담당자', '의뢰인', '연락처', '소재지', '동', '호',
    '건물유형', '건물유형메모', '거래유형', '매매가', '보증금', '월세', '권리금',
    '방', '욕실', '발코니', '주차', '주차대수',
    '소유자관계', '집주인연락처', '현재상태', '융자', '융자금액', '이사희망일', '이사협의',
    '현장방문', '현장방문메모', '관리비', '관리비없음', '관리비포함', '관리비포함기타',
    '엘리베이터', '난방', '방향', '방향기준', '수리누수', '수리메모', '포함옵션', '옵션기타',
    '인터넷광고', '사진동의', '공동중개', '통신사', '서명', '타사', '확인필요', '확인메모',
    '광고동의', '공개여부', '여백메모', '확인메모', '사진수', '위도', '경도', 'id'
  ], ',');

  select coalesce(string_agg(concat_ws(',',
      public.csv_escape(l.status),
      public.csv_escape(l.written_date),
      public.csv_escape(l.agent),
      public.csv_escape(l.name),
      public.csv_escape(l.phone),
      public.csv_escape(l.address),
      public.csv_escape(l.dong),
      public.csv_escape(l.ho),
      public.csv_escape(l.building_type),
      public.csv_escape(l.building_etc),
      public.csv_escape(l.deal_type),
      public.csv_escape(l.sale_price),
      public.csv_escape(l.deposit),
      public.csv_escape(l.monthly),
      public.csv_escape(l.premium),
      public.csv_escape(l.rooms),
      public.csv_escape(l.baths),
      public.csv_escape(l.balconies),
      public.csv_escape(l.parking),
      public.csv_escape(l.parking_count),
      public.csv_escape(l.owner_relation),
      public.csv_escape(l.landlord_phone),
      public.csv_escape(l.current_status),
      public.csv_escape(l.loan),
      public.csv_escape(l.loan_amount),
      public.csv_escape(l.move_date),
      public.csv_escape(case when l.move_nego then '협의가능' else '' end),
      public.csv_escape(l.visit_type),
      public.csv_escape(l.visit_memo),
      public.csv_escape(l.fee),
      public.csv_escape(case when l.fee_none then '별도 없음' else '' end),
      public.csv_escape(coalesce((select string_agg(x, ' · ') from jsonb_array_elements_text(l.fee_includes) x), '')),
      public.csv_escape(l.fee_include_etc),
      public.csv_escape(l.elevator),
      public.csv_escape(l.heating),
      public.csv_escape(l.direction),
      public.csv_escape(l.direction_basis),
      public.csv_escape(l.repair),
      public.csv_escape(l.repair_memo),
      public.csv_escape(coalesce((select string_agg(x, ' · ') from jsonb_array_elements_text(l.options) x), '')),
      public.csv_escape(l.option_etc),
      public.csv_escape(case when l.ad_consent then '동의함' else '동의안함' end),
      public.csv_escape(l.photo_consent),
      public.csv_escape(l.co_broker),
      public.csv_escape(l.carrier),
      public.csv_escape(l.sign_name),
      public.csv_escape(l.co_agency),
      public.csv_escape(case when l.needs_check then 'Y' else '' end),
      public.csv_escape(l.check_note),
      public.csv_escape(case when l.is_public then 'Y' else 'N' end),
      public.csv_escape(l.memo),
      public.csv_escape(l.office_memo),
      public.csv_escape(coalesce(jsonb_array_length(l.photos), 0)::text),
      public.csv_escape(coalesce(l.lat::text, '')),
      public.csv_escape(coalesce(l.lng::text, '')),
      public.csv_escape(l.id)
    ), E'\n' order by l.created_at), '')
  into v_rows
  from public.listings l;

  return v_head || E'\n' || v_rows;
end;
$$;

-- ---------------------------------------------------------------------------
-- 7. Storage — listing-photos PRIVATE 버킷 + 활성 직원 전용 정책
-- ---------------------------------------------------------------------------
insert into storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
values (
  'listing-photos',
  'listing-photos',
  false,
  20971520,
  array['image/jpeg', 'image/png', 'image/webp', 'image/heic', 'image/heif']
)
on conflict (id) do update
  set public = false,
      file_size_limit = 20971520,
      allowed_mime_types = array['image/jpeg', 'image/png', 'image/webp', 'image/heic', 'image/heif'];

drop policy if exists "listing_photos_select_active_staff" on storage.objects;
create policy "listing_photos_select_active_staff"
  on storage.objects
  for select
  to authenticated
  using (bucket_id = 'listing-photos' and public.is_active_staff());

drop policy if exists "listing_photos_insert_active_staff" on storage.objects;
create policy "listing_photos_insert_active_staff"
  on storage.objects
  for insert
  to authenticated
  with check (bucket_id = 'listing-photos' and public.is_active_staff());

drop policy if exists "listing_photos_update_active_staff" on storage.objects;
create policy "listing_photos_update_active_staff"
  on storage.objects
  for update
  to authenticated
  using (bucket_id = 'listing-photos' and public.is_active_staff())
  with check (bucket_id = 'listing-photos' and public.is_active_staff());

drop policy if exists "listing_photos_delete_active_staff" on storage.objects;
create policy "listing_photos_delete_active_staff"
  on storage.objects
  for delete
  to authenticated
  using (bucket_id = 'listing-photos' and public.is_active_staff());

-- ---------------------------------------------------------------------------
-- 8. 함수 실행 권한 (anon 차단 · authenticated 허용)
-- ---------------------------------------------------------------------------
revoke all on function public.export_listings_csv() from public;
revoke all on function public.export_listings_csv() from anon;
grant execute on function public.export_listings_csv() to authenticated;

revoke all on function public.is_active_staff() from public;
revoke all on function public.is_active_staff() from anon;
grant execute on function public.is_active_staff() to authenticated;

revoke all on function public.is_admin_staff() from public;
revoke all on function public.is_admin_staff() from anon;
grant execute on function public.is_admin_staff() to authenticated;

revoke all on function public.can_export_data() from public;
revoke all on function public.can_export_data() from anon;
grant execute on function public.can_export_data() to authenticated;

-- ---------------------------------------------------------------------------
-- 9. 확인용 (실행 후 눈으로 확인)
-- ---------------------------------------------------------------------------
select 'staff_profiles' as table_name, count(*) as rows from public.staff_profiles
union all select 'listings', count(*) from public.listings
union all select 'customers', count(*) from public.customers;

select id, name, public, file_size_limit
from storage.buckets
where id = 'listing-photos';
