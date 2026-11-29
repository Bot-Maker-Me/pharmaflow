-- How each pharmacy writes sigs (learned by the agent from the prescriptions already finished in Kroll).
CREATE TABLE IF NOT EXISTS public.sig_style (
  store_id text PRIMARY KEY,
  style jsonb NOT NULL DEFAULT '{}'::jsonb,
  updated_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE public.sig_style ENABLE ROW LEVEL SECURITY;   -- only the service role (serverless functions) reads/writes it

GRANT SELECT, INSERT, UPDATE, DELETE ON public.sig_style TO service_role;
