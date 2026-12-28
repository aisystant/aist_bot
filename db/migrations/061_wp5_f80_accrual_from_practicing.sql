-- WP-5 F80. Execute through 061_wp5_f80_accrual_from_practicing.py, which checks
-- the deployed bodies, saves a rollback and patches compute_effective_amount_v4.
CREATE OR REPLACE FUNCTION public._lookup_qualification_level(p_account_id uuid)
 RETURNS integer
 LANGUAGE plpgsql
 STABLE
AS $function$
DECLARE
    v_level INT;
BEGIN
    SELECT qualification_level INTO v_level
    FROM _foreign_indicators.calculated_profile
    WHERE account_id = p_account_id;

    -- Most accounts have no level in the profile. The learning platform journal
    -- knows it; without this step a certified person was treated as a stage 1 student.
    IF v_level IS NULL THEN
        SELECT (payload->>'level_number')::int INTO v_level
        FROM _foreign_learning.domain_event
        WHERE account_id = p_account_id
          AND event_type = 'qualification_granted'
          AND payload->>'level_number' ~ '^([1-9]|1[01])$'
        ORDER BY occurred_at DESC, id DESC
        LIMIT 1;
    END IF;

    RETURN COALESCE(v_level, 4);  -- Uchenik baseline: the stage decides
END;
$function$;
