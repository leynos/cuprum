Feature: Pipeline execution with stream backend selection
  Pipelines produce correct results regardless of whether the pure
  Python or Rust stream backend is used for inter-stage pumping.

  Scenario: Pipeline streams output using the Python backend
    Given the stream backend is set to python
    And a two stage python pipeline with an uppercasing downstream stage
    When I run the pipeline synchronously
    Then the pipeline stdout is the uppercased input
    And all stages exit successfully

  Scenario: Pipeline streams output using the Rust backend
    Given the stream backend is set to rust
    And a two stage python pipeline with an uppercasing downstream stage
    When I run the pipeline synchronously
    Then the pipeline stdout is the uppercased input
    And all stages exit successfully

  Scenario: Pipeline streams output using the auto backend
    Given the stream backend is set to auto
    And a two stage python pipeline with an uppercasing downstream stage
    When I run the pipeline synchronously
    Then the pipeline stdout is the uppercased input
    And all stages exit successfully

  Scenario: Pipeline falls back to Python pumping when Rust cannot use FDs
    Given the stream backend is set to rust
    And the Rust extension is reported as available
    And inter-stage file descriptor extraction fails
    And a two stage python pipeline with an uppercasing downstream stage
    When I run the pipeline synchronously
    Then the pipeline stdout is the uppercased input
    And all stages exit successfully
    And the Python pump fallback is used

  Scenario: A continuing producer settles when the Rust pump falls back
    Given the stream backend is set to rust
    And the Rust extension is reported as available
    And inter-stage file descriptor extraction fails
    And a continuing producer piped into an early-exiting consumer
    When I run the pipeline synchronously with a deadline
    Then the pipeline settles within its deadline
    And the early consumer reports completion and exits successfully
    And the Python pump fallback is used

  Scenario: A continuing producer settles under the Python backend
    Given the stream backend is set to python
    And a continuing producer piped into an early-exiting consumer
    When I run the pipeline asynchronously under a watchdog without a timeout
    Then the pipeline settles within its deadline
    And the early consumer reports completion and exits successfully
    And the released producer exits with the broken-pipe status
    And the pipeline reports the producer as its failure

  Scenario: A continuing producer settles under the Rust backend
    Given the stream backend is set to rust
    And a continuing producer piped into an early-exiting consumer
    When I run the pipeline asynchronously under a watchdog without a timeout
    Then the pipeline settles within its deadline
    And the early consumer reports completion and exits successfully
    And the native pump is submitted for the hop
    And the released producer exits with the broken-pipe status
    And the pipeline reports the producer as its failure

  Scenario: A continuing producer settles under the auto backend
    Given the stream backend is set to auto
    And a continuing producer piped into an early-exiting consumer
    When I run the pipeline asynchronously under a watchdog without a timeout
    Then the pipeline settles within its deadline
    And the early consumer reports completion and exits successfully
    And the native pump is submitted for the hop
    And the released producer exits with the broken-pipe status
    And the pipeline reports the producer as its failure

  Scenario Outline: Pipeline raises when Rust is forced but unavailable
    Given the stream backend is set to rust
    And the Rust extension is not available for pipeline execution
    And a two stage python pipeline with an <mode> downstream stage
    When I attempt to run the pipeline under a watchdog without a timeout
    Then an ImportError is raised during pipeline execution

    Examples:
      | mode                |
      | immediately-exiting |
      | uppercasing         |
