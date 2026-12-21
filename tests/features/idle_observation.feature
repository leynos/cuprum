Feature: Observe parent-side idle heartbeats

  Scenario: Registration leaves timing opt-in
    When a registered observer watches runs with and without an interval
    Then only the run with an interval emits idle events
