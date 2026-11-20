@WIZ-2 @browser
Feature: Admin login
  Placeholder browser scenario. It skips itself until the admin interface (WIZ-1)
  is part of the acceptance stack; replace it with the real WIZ-2 criteria then.

  Scenario: The admin sign-in page loads
    Given the admin interface is running
    And I open the admin page /login
    Then I see the heading "Sign in"
