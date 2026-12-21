Feature: Capture survives presentation loss
  Scenario: A command produces more than the presentation queue can hold
    Given a command with a one-byte presentation queue
    When I capture and echo a longer line
    Then capture retains the whole line and the result reports presentation loss

  Scenario Outline: Presentation refusal leaves a complete result
    Given a command with a one-byte presentation queue
    When I consume a longer line through a <route>
    Then capture retains the whole line and the result reports presentation loss

    Examples:
      | route       |
      | pipeline    |
      | line stream |
      | handle      |
