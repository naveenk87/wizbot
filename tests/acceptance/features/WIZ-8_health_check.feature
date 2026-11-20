@WIZ-8 @api
Feature: Health check
  The messaging API reports its own health and the health of its database,
  so the stack can be checked before any other scenario runs.

  # AC: `docker compose up` starts the API and Postgres, and GET /health returns 200 with database "ok".
  Scenario: Health check reports the database is ok
    Given the stack is running
    When I call /health
    Then the response status is 200
    And the database is ok
