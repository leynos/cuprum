Feature: Concurrent live-byte drain

  A caller observes both of a running child's byte streams at once, so neither
  stream can block the child while the other is being read.

  Scenario: The safe default drains both streams to their ends
    Given a child that fills stderr before it writes stdout
    When the caller drains both streams with one consumer each
    Then both streams report EOF
    And each consumer received exactly its stream's bytes
    And the settled byte result still carries both streams

  Scenario: A one-consumer drain still services the unwanted stream
    Given a child that fills stderr before it writes stdout
    When the caller drains stdout with a consumer and omits stderr
    Then both streams report EOF
    And the stderr consumer received nothing
    And the stdout consumer received the child's four bytes

  Scenario: Draining leaves the child running
    Given a child that writes one byte and then waits to be stopped
    When the caller drains both streams
    Then the run has not settled
    And the child is still running
    And the drain ends cleanly once the child is released

  Scenario: A second drain is refused while one owns the readers
    Given a child that writes one byte and then waits to be stopped
    When the caller starts a drain and then attempts another
    Then the second drain raises StreamClaimedError
    And the first drain still reaches a clean end

  Scenario: Draining reports a stream that was already closed
    Given a child that writes to stdout and stderr and exits
    When the caller closes stdout and then drains both streams
    Then stdout reports READER_CLOSED
    And stderr reports EOF
    And the child exited successfully

  Scenario: Draining returns while the child waits for input
    Given a child that closes both streams and keeps waiting for input
    When the caller drains before releasing the child's input
    Then both streams report EOF
    And the child is still running when the drain returns
    And the child exited successfully
