-- Correcties voor een foute hartslagband. De sync vervangt trainingen steeds opnieuw, daarom
-- past een trigger de correctie bij elke schrijfactie toe. Ter documentatie/herstel.
-- Alle tijd boven Z2 was meetfout en telt als Z1 (alleen gebruiken bij een rustige run op vast tempo).
-- De gemeten waarden blijven bewaard in raw.hartslagOrigineel.
create table if not exists public.hartslag_correcties (
  owner text not null,
  activity_id text not null,
  gemiddeld numeric not null,     -- hele run, met de geschatte km's
  maximaal numeric not null,
  goed_vanaf_km integer not null, -- eerste hele km met een goede hartslag; ervoor wordt het geschat
  reden text,
  created_at timestamptz not null default now(),
  primary key (owner, activity_id)
);
alter table public.hartslag_correcties enable row level security;
revoke all on public.hartslag_correcties from anon, authenticated;
grant all on public.hartslag_correcties to service_role;

create or replace function public.hartslag_correctie_training() returns trigger
language plpgsql security definer set search_path = '' as $$
declare c public.hartslag_correcties; r jsonb := new.raw;
begin
  if r is null or r ? 'hartslagOrigineel' then return new; end if;
  select * into c from public.hartslag_correcties where owner = new.owner and activity_id = r->>'activityId';
  if not found then return new; end if;
  new.raw := r || jsonb_build_object(
    'hartslagOrigineel', jsonb_build_object('averageHR', r->'averageHR', 'maxHR', r->'maxHR', 'z1', r->'hrTimeInZone_1',
      'z3', r->'hrTimeInZone_3', 'z4', r->'hrTimeInZone_4', 'z5', r->'hrTimeInZone_5', 'aerobicTrainingEffect', r->'aerobicTrainingEffect'),
    'averageHR', c.gemiddeld, 'maxHR', c.maximaal,
    'hrTimeInZone_1', coalesce((r->>'hrTimeInZone_1')::numeric,0) + coalesce((r->>'hrTimeInZone_3')::numeric,0)
      + coalesce((r->>'hrTimeInZone_4')::numeric,0) + coalesce((r->>'hrTimeInZone_5')::numeric,0),
    'hrTimeInZone_3', 0, 'hrTimeInZone_4', 0, 'hrTimeInZone_5', 0);
  new.avg_heartrate := c.gemiddeld;
  new.max_heartrate := c.maximaal;
  new.training_effect_aerobic := null; -- door Garmin uit de foute hartslag berekend
  return new;
end $$;

-- De foute km's komen op de rechte lijn door de goede km's te liggen, met geschat = true.
create or replace function public.hartslag_correctie_kilometers() returns trigger
language plpgsql security definer set search_path = '' as $$
declare c public.hartslag_correcties; helling numeric; begin_hs numeric;
begin
  select * into c from public.hartslag_correcties where owner = new.owner and activity_id = new.activity_id;
  if not found then return new; end if;
  select regr_slope((k->>'hs')::float8, nr::float8), regr_intercept((k->>'hs')::float8, nr::float8) into helling, begin_hs
    from jsonb_array_elements(new.kms) with ordinality as x(k, nr) where nr >= c.goed_vanaf_km and k->>'hs' is not null;
  select coalesce(jsonb_agg(case when nr < c.goed_vanaf_km
      then k || jsonb_build_object('hs', round(begin_hs + helling * nr, 1), 'geschat', true) else k end order by nr), '[]'::jsonb)
    into new.kms from jsonb_array_elements(new.kms) with ordinality as x(k, nr);
  return new;
end $$;
revoke execute on function public.hartslag_correctie_training(), public.hartslag_correctie_kilometers() from public, anon, authenticated;

create or replace trigger hartslag_correctie before insert or update on public.training
  for each row execute function public.hartslag_correctie_training();
create or replace trigger hartslag_correctie before insert or update on public.training_kilometers
  for each row execute function public.hartslag_correctie_kilometers();
