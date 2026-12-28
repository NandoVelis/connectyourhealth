-- Trainingsplan naar Garmin (scripts/plan_naar_garmin.py). Ter documentatie/herstel.
-- workout: stappen per loopje (zie de kop van het script); null = onbekend, [] = rustdag.
-- garmin:  wat er het laatst is verstuurd.
alter table public.planned_trainings
  add column if not exists workout jsonb,
  add column if not exists garmin jsonb,
  add column if not exists herstel jsonb;  -- Garmins hersteltijd, zie het script

-- Naast de directe start na een aanpassing: elke ochtend (hersteltijd vandaag) en
-- avond (hersteltijd morgen).
select cron.schedule('plan-naar-garmin', '40 5,17 * * *', $$
  select net.http_post(
    url := 'https://mhvduufxeqyxgkkvwimx.supabase.co/functions/v1/trigger-garmin-sync',
    headers := '{"Content-Type":"application/json"}'::jsonb,
    body := '{"workflow":"plan"}'::jsonb)
$$);
