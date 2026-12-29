-- Tijd en hartslag per km (scripts/garmin_kilometers.py). Ter documentatie/herstel.
create table if not exists public.training_kilometers (
  owner text not null,
  activity_id text not null,
  training_date date not null,
  kms jsonb not null,
  loopband boolean not null default false, -- nooit met buitenruns vergelijken
  created_at timestamptz not null default now(),
  primary key (owner, activity_id)
);
alter table public.training_kilometers enable row level security;
revoke all on public.training_kilometers from anon, authenticated;
grant select on public.training_kilometers to authenticated;
grant all on public.training_kilometers to service_role;
create policy training_kilometers_lezen on public.training_kilometers for select to authenticated
  using (((select auth.jwt()) ->> 'email') = any (array['nandovelis@gmail.com','nandovelis@connectyou.nl']));
