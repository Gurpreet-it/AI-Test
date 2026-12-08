BEGIN
  FOR r IN (SELECT object_type, object_name FROM user_objects WHERE status = 'INVALID' AND object_type IN ('PROCEDURE','TRIGGER')) LOOP
    BEGIN
      EXECUTE IMMEDIATE 'ALTER ' || r.object_type || ' ' || r.object_name || ' COMPILE';
    EXCEPTION WHEN OTHERS THEN
      DBMS_OUTPUT.PUT_LINE('Failed to compile ' || r.object_type || ': ' || r.object_name || ' - ' || SQLERRM);
    END;
  END LOOP;
END;
/
