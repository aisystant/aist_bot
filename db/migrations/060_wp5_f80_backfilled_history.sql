-- WP-5 F80. Execute through 060_wp5_f80_backfilled_history.py, which checks the
-- deployed body and saves a rollback. Supersedes this function from 052.
CREATE OR REPLACE FUNCTION public._wp5_subscription_evidence(
 p_account_id uuid, p_occurred_at timestamptz)
RETURNS jsonb LANGUAGE plpgsql STABLE
SET search_path = pg_catalog, pg_temp
SET TimeZone = 'UTC'
AS $$
DECLARE
 c record;
 e record;
 v_from timestamptz;
 v_to timestamptz;
 v_status text;
 v_history boolean;
 v_recorded boolean;
 v_unknown boolean := false;
 v_source text;
BEGIN
 IF p_occurred_at IS NULL THEN
   RAISE EXCEPTION 'WP-5 F80: occurrence time required' USING ERRCODE='22004';
 END IF;
 FOR c IN SELECT contract_id,valid_from,valid_to,status FROM _foreign_subscription.contract
          WHERE account_id=p_account_id ORDER BY valid_from,contract_id
 LOOP
   SELECT EXISTS(SELECT 1 FROM _foreign_subscription.contract_event
                 WHERE contract_id=c.contract_id) INTO v_history;
   IF v_history THEN
     SELECT snapshot, event_type INTO e FROM _foreign_subscription.contract_event
     WHERE contract_id=c.contract_id AND occurred_at<=p_occurred_at
     ORDER BY occurred_at DESC,event_id DESC LIMIT 1;
     v_source := 'lifecycle_snapshot';
     v_recorded := FOUND;
     IF NOT v_recorded THEN
       -- The action precedes the journal of this contract. Its opening record
       -- carries the contract interval, which can start before the record.
       SELECT snapshot, event_type INTO e FROM _foreign_subscription.contract_event
       WHERE contract_id=c.contract_id ORDER BY occurred_at,event_id LIMIT 1;
       v_source := 'opening_snapshot';
     END IF;
     IF (NOT v_recorded AND e.event_type IS DISTINCT FROM 'created')
        OR e.snapshot IS NULL OR NOT(e.snapshot ?& ARRAY['status','valid_from','valid_to']) THEN
       -- A journal without a complete opening record cannot prove either
       -- entitlement or absence.
       v_unknown := true;
       CONTINUE;
     END IF;
     BEGIN
       v_from := (e.snapshot->>'valid_from')::timestamptz;
       v_to := (e.snapshot->>'valid_to')::timestamptz;
     EXCEPTION WHEN invalid_datetime_format OR datetime_field_overflow THEN
       v_unknown := true;
       CONTINUE;
     END;
     v_status := e.snapshot->>'status';
     IF NOT v_recorded AND (v_status IS NULL OR v_status NOT IN ('active','expired')) THEN
       -- A pause or cancellation may already have moved the interval, so it
       -- proves neither entitlement nor absence for an earlier action.
       v_unknown := true;
       CONTINUE;
     END IF;
   ELSE
     v_from := c.valid_from; v_to := c.valid_to; v_status := c.status;
     v_source := 'contract_interval';
     v_recorded := false;
   END IF;
   IF v_from IS NULL OR v_to IS NULL OR v_to<=v_from THEN
     v_unknown := true;
     CONTINUE;
   END IF;
   IF p_occurred_at<v_from OR p_occurred_at>=v_to THEN CONTINUE; END IF;
   IF v_status IN ('active','expired') THEN
     RETURN jsonb_build_object('eligible',true,'contract_id',c.contract_id,
       'status',v_status,'source',v_source,'valid_from',v_from,'valid_to',v_to);
   ELSIF v_recorded AND v_status IN ('paused','cancelled','pending') THEN
     CONTINUE;
   ELSE
     -- A later paused/cancelled status cannot reconstruct a past entitlement.
     v_unknown := true;
   END IF;
 END LOOP;
 IF v_unknown THEN
   RAISE EXCEPTION 'WP-5 F80: subscription history is insufficient' USING ERRCODE='22023';
 END IF;
 RETURN jsonb_build_object('eligible',false,'source','no_covering_contract');
END;
$$;
