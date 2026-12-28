-- WP-5 F80: the first-payment gift is a fixed amount granted by the first paid contract.
-- Run by 062_wp5_f80_first_contract_gift.py as rewards_points_engine_owner.

-- The single definition of who is owed the gift; also used to show the list before a run.
-- Only the very first contract counts: an earlier one that was cancelled or carries no
-- payment closes the way to the gift. A guest pass is a free trial, not a subscription:
-- it neither earns the gift nor uses it up. Payments older than the contract table are covered
-- by the guard rows that the installer writes.
CREATE FUNCTION public.first_contract_gift_candidates_v1(p_since timestamptz)
RETURNS TABLE (account_id uuid, contract_id uuid, valid_from timestamptz, payment_ref text)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path TO 'pg_catalog', 'public', 'pg_temp'
SET "TimeZone" TO 'UTC'
AS $function$
 SELECT f.account_id, f.contract_id, f.valid_from, f.activating_payment_ref
 FROM (
   SELECT DISTINCT ON (c.account_id)
     c.account_id, c.contract_id, c.valid_from, c.activating_payment_ref, c.status
   FROM _foreign_subscription.contract c
   WHERE c.account_id IS NOT NULL AND c.status <> 'pending'
     AND coalesce(c.activating_payment_ref, '') NOT LIKE 'guest-pass:%'
   ORDER BY c.account_id, c.valid_from, c.contract_id
 ) f
 WHERE f.status <> 'cancelled' AND f.activating_payment_ref IS NOT NULL
   AND f.valid_from >= p_since AND f.valid_from <= CURRENT_TIMESTAMP
   AND NOT EXISTS (SELECT 1 FROM public.first_payment_guard g WHERE g.account_id = f.account_id)
   AND NOT EXISTS (
     SELECT 1 FROM public.applied_events a
     WHERE a.account_id = f.account_id AND a.effective > 0
       AND a.event_type IN ('first_payment_detected', 'subscription_first_purchased'))
 ORDER BY f.valid_from, f.contract_id
$function$;

-- Contracts come from the learning platform without a journal event, so the gift has its
-- own negative id range. The guard row, shared with the payment_received hook of the
-- projection worker, keeps the gift once per account whichever path comes first.
CREATE FUNCTION public.apply_first_contract_gifts_v1(p_since timestamptz, p_limit integer)
RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER
SET search_path TO 'pg_catalog', 'public', 'pg_temp'
SET "TimeZone" TO 'UTC'
AS $function$
DECLARE
 v_rule record;
 v_contract record;
 v_event_id bigint;
 v_subscription jsonb;
 v_eligible boolean;
 v_credited integer := 0;
 v_failed integer := 0;
BEGIN
 IF p_since IS NULL OR p_limit IS NULL OR p_limit <= 0 THEN
   RAISE EXCEPTION 'WP-5 F80: gift start date and positive limit required' USING ERRCODE='22004';
 END IF;
 IF p_since < '2026-06-01T00:00:00Z' THEN
   RAISE EXCEPTION 'WP-5 F80: gifts by contract start on 2026-06-01' USING ERRCODE='22023';
 END IF;
 SELECT rule_id, amount INTO v_rule
 FROM _foreign_reference.reward_rules
 WHERE trigger_event = 'first_payment_detected' AND reward_kind = 'points'
   AND match_condition IS NULL
   AND valid_from <= CURRENT_TIMESTAMP AND (valid_to IS NULL OR valid_to > CURRENT_TIMESTAMP)
   AND EXISTS (SELECT 1 FROM _foreign_reference.loyalty_pool_config
               WHERE valid_to IS NULL AND use_v4_formula)
 ORDER BY valid_from DESC LIMIT 1;
 IF NOT FOUND OR v_rule.amount IS NULL OR v_rule.amount <= 0 THEN
   RAISE EXCEPTION 'WP-5 F80: no active first payment rule' USING ERRCODE='22023';
 END IF;

 FOR v_contract IN
   SELECT * FROM public.first_contract_gift_candidates_v1(p_since)
 LOOP
   -- Failed contracts do not use up the limit, or they would block everyone behind them.
   EXIT WHEN v_credited >= p_limit;
   BEGIN
     INSERT INTO public.first_payment_guard (account_id, payment_ref, occurred_at, source)
     VALUES (v_contract.account_id, v_contract.payment_ref, v_contract.valid_from, 'live')
     ON CONFLICT (account_id) DO NOTHING;
     IF NOT FOUND THEN
       CONTINUE;
     END IF;
     -- Guard first, account lock second: the payment_received hook takes them in this order.
     PERFORM pg_catalog.pg_advisory_xact_lock(
       pg_catalog.hashtextextended('wp547:account:' || v_contract.account_id::text, 0));

     v_subscription := public._wp5_subscription_evidence(v_contract.account_id, v_contract.valid_from);
     v_eligible := (v_subscription->>'eligible')::boolean;
     v_event_id := -3000000000000 - nextval('public.first_contract_gift_seq');
     INSERT INTO public.applied_events (
       event_id, account_id, event_type, base_amount,
       dom_mult, qual_mult, streak_mult, daily_cap,
       raw_amount, effective, cap_truncated, bonuses_eligible,
       applied_at, payload_snapshot, rule_id, external_id
     ) VALUES (
       v_event_id, v_contract.account_id, 'first_payment_detected', v_rule.amount,
       1.0, 1.0, 1.0, v_rule.amount,
       v_rule.amount, v_rule.amount, FALSE, v_eligible,
       CURRENT_TIMESTAMP,
       jsonb_build_object(
         'fixed_amount', TRUE,
         'contract_id', v_contract.contract_id,
         'occurred_at', v_contract.valid_from,
         'ingested_at', CURRENT_TIMESTAMP,
         'subscription', v_subscription,
         'bonuses_eligible', v_eligible,
         'wp', 5
       ),
       v_rule.rule_id, 'first-contract:' || v_contract.contract_id
     );
     -- The balance trigger adds a growth of points to earned_total by itself.
     IF v_eligible THEN
       INSERT INTO public.point_balances AS b (account_id, points, last_updated, last_event_id)
       VALUES (v_contract.account_id, v_rule.amount, CURRENT_TIMESTAMP, v_event_id)
       ON CONFLICT (account_id) DO UPDATE
       SET points = b.points + EXCLUDED.points, last_updated = EXCLUDED.last_updated;
     ELSE
       INSERT INTO public.point_balances AS b (account_id, points, earned_total, last_updated, last_event_id)
       VALUES (v_contract.account_id, 0, v_rule.amount, CURRENT_TIMESTAMP, v_event_id)
       ON CONFLICT (account_id) DO UPDATE
       SET earned_total = b.earned_total + EXCLUDED.earned_total, last_updated = EXCLUDED.last_updated;
     END IF;
     v_credited := v_credited + 1;
   EXCEPTION WHEN OTHERS THEN
     -- One unprovable contract must not hold back the others; it stays a candidate.
     v_failed := v_failed + 1;
     RAISE WARNING 'WP-5 F80: gift for contract % failed: % %', v_contract.contract_id, SQLSTATE, SQLERRM;
   END;
 END LOOP;
 RETURN jsonb_build_object('credited', v_credited, 'failed', v_failed);
END;
$function$;

-- Row of qualification_levels_v4 that pays the account, by the same rule as
-- compute_effective_amount_v4; readers use it instead of copying the rule.
CREATE FUNCTION public.points_level_v1(p_account_id uuid)
RETURNS integer
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path TO 'pg_catalog', 'public', 'pg_temp'
AS $function$
DECLARE
 v_level integer := public._lookup_qualification_level(p_account_id);
BEGIN
 IF v_level BETWEEN 5 AND 11 THEN
   RETURN v_level + 1;
 END IF;
 RETURN (public._wp5_stage_evidence(p_account_id)->>'stage')::integer;
END;
$function$;

REVOKE ALL ON FUNCTION public.first_contract_gift_candidates_v1(timestamptz),
 public.apply_first_contract_gifts_v1(timestamptz, integer),
 public.points_level_v1(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.apply_first_contract_gifts_v1(timestamptz, integer)
 TO projection_writer_rewards;
