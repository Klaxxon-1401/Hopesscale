-- Additive least-privilege grants. Review role ownership and existing grants first.
-- Run after the corresponding schema migrations. No REVOKE is performed, so
-- referral audit and award permissions already granted remain unchanged.
BEGIN;
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='hopesscale') THEN
    RAISE EXCEPTION 'Application role hopesscale is missing; manual provisioning required';
  END IF;
END $$;
GRANT USAGE ON SCHEMA public TO hopesscale;
GRANT SELECT, INSERT, UPDATE ON TABLE public.email_otp_challenges TO hopesscale;
GRANT SELECT, INSERT, UPDATE ON TABLE public.profile_change_requests TO hopesscale;
GRANT SELECT, INSERT, UPDATE ON TABLE public.withdrawal_addresses TO hopesscale;
GRANT SELECT, INSERT, UPDATE ON TABLE public.withdrawal_address_change_requests TO hopesscale;
GRANT SELECT, INSERT, UPDATE ON TABLE public.referral_level_sets TO hopesscale;
GRANT SELECT, INSERT, UPDATE ON TABLE public.referral_memberships TO hopesscale;
GRANT SELECT, INSERT, UPDATE ON TABLE public.referral_deposit_snapshots TO hopesscale;
-- Preserve the existing least-privilege referral permissions. Awards are read
-- for idempotency and summaries, then inserted; audit rows are append-only.
GRANT SELECT, INSERT ON TABLE public.referral_awards TO hopesscale;
GRANT INSERT ON TABLE public.referral_audit TO hopesscale;
GRANT SELECT, INSERT, UPDATE ON TABLE public.deposit_referral_commissions TO hopesscale;
GRANT SELECT, INSERT, UPDATE ON TABLE public.investment_return_settlements TO hopesscale;
GRANT SELECT, INSERT, UPDATE ON TABLE public.investment_return_accruals TO hopesscale;
COMMIT;
