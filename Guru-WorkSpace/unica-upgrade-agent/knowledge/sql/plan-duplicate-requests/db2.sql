SELECT proj_request_id, COUNT(proj_request_id) AS num FROM uap_projects
WHERE proj_request_id IN (SELECT project_id FROM uap_projects WHERE state_code = 'ACCEPTED')
GROUP BY proj_request_id HAVING COUNT(proj_request_id) > 1;
