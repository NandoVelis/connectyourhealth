-- Trainingsplan naar Garmin (scripts/plan_naar_garmin.py). Ter documentatie/herstel.
-- workout: stappen per loopje (zie de kop van het script); null = onbekend, [] = rustdag.
-- garmin:  wat er het laatst is verstuurd.
alter table public.planned_trainings
  add column if not exists workout jsonb,
  add column if not exists garmin jsonb;

-- Vangnet naast de directe start na een aanpassing: elke avond en nacht.
select cron.schedule('plan-naar-garmin', '10 3,17 * * *', $$
  select net.http_post(
    url := 'https://mhvduufxeqyxgkkvwimx.supabase.co/functions/v1/trigger-garmin-sync',
    headers := '{"Content-Type":"application/json"}'::jsonb,
    body := '{"workflow":"plan"}'::jsonb)
$$);
