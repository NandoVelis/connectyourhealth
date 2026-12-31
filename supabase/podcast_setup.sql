-- Podcasts ophalen en samenvatten (fetch-podcast.yml). Ter documentatie/herstel.
-- Elke nacht om 03:23 Nederlandse tijd, zomer en winter: vóór 09:00, zodat het de
-- AI-vragen gebruikt die van de vorige dag over zijn.
select cron.schedule('podcasts-ophalen', '23 1,2 * * *', $$
  select net.http_post(
    url := 'https://mhvduufxeqyxgkkvwimx.supabase.co/functions/v1/trigger-garmin-sync',
    headers := '{"Content-Type":"application/json"}'::jsonb,
    body := '{"workflow":"podcast"}'::jsonb,
    timeout_milliseconds := 30000)
  where extract(hour from (now() at time zone 'Europe/Amsterdam')) = 3
$$);
