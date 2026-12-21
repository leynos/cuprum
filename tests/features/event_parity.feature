Feature: Event parity across hook types and output modes
  Observe hooks receive the same line events whatever shape the hook has and
  whatever else consumes the output. These scenarios use only the public API:
  no injected clock and no private seam.

  Scenario Outline: A hook sees the same line events in every output mode
    Given a command that writes known lines to both streams from a known directory and environment
    And an observe hook that is <hook> which retains every event
    When the command runs with <mode>
    Then the hook retains each stream's lines in print order
    And every line event names the command, its directory, its environment, and its process
    And every line event carries a wall-clock timestamp in seconds since the epoch

    Examples:
      | hook         | mode                             |
      | synchronous  | capture only                     |
      | synchronous  | echo only                        |
      | synchronous  | a line callback only             |
      | synchronous  | capture, echo, and line callback |
      | asynchronous | capture only                     |
      | asynchronous | echo only                        |
      | asynchronous | a line callback only             |
      | asynchronous | capture, echo, and line callback |

  Scenario: A run that reads no output reports its lifecycle and no lines
    Given a command that writes known lines to both streams from a known directory and environment
    And an asynchronous observe hook that retains every event
    When the command runs with no capture, echo, or line callback
    Then the hook retains no line events
    And the hook retains one plan, start, exit, and settled event

  Scenario: Synchronous and asynchronous hooks receive the same events
    Given a two stage pipeline that writes known lines to both streams
    And a synchronous observe hook that retains every event
    And an asynchronous observe hook that retains every event
    When the pipeline runs with capture, echo, and line callback
    Then both hooks retain the same event objects for each stage and phase
