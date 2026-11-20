@WIZ-17
Feature: Graph API mock for acceptance tests
  The acceptance stack sends WhatsApp Graph API calls to a local mock that records
  them, so scenarios can assert on outgoing messages without reaching Meta.

  # AC: The Graph API mock records calls so scenarios can assert on outgoing messages.
  Scenario: The mock records an outgoing text message
    Given the Graph API mock is running
    When a client sends the text "Hello from WizBot" to "447700900123" through the Graph API
    Then the response status is 200
    And WhatsApp received 1 message
    And WhatsApp received a text message to "447700900123" containing "Hello from WizBot"

  Scenario: The mock can be told to reject a send
    Given the Graph API mock is running
    And WhatsApp will reject the next send with status 400
    When a client sends the text "This one fails" to "447700900123" through the Graph API
    Then the response status is 400

  Scenario: Each scenario starts with an empty call log
    Given the Graph API mock is running
    Then WhatsApp received no messages
