Feature: Capture survives presentation loss
  Scenario: A command produces more than the presentation queue can hold
    Given a command with a one-byte presentation queue
    When I capture and echo a longer line
    Then capture retains the whole line and the result reports presentation loss
