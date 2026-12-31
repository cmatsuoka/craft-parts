***************************************
Using craft-parts from the command line
***************************************

The CLI tool
============

Parts processing can be also executed directly from the command line
by invoking the module's main entry point. This can be useful for
debugging, or to experiment different configuration options::

  $ python3 -mcraft_parts pull
  Execute: Pull foo
  $ python3 -mcraft_parts --dry-run --show-skipped
  Skip pull foo (already ran)
  Build foo
  Stage foo
  Prime foo

By default, parts will be read from a file called ``parts.yaml``. Run
the tool with ``--help`` for a list of valid arguments.

Parallel execution
==================

Lifecycle steps can be executed in parallel by requesting worker slots
with the ``--slots`` argument::

  $ python3 -mcraft_parts --slots 4 build

Action output is streamed live as it arrives, and a failing action
stops the remaining actions and terminates the run with an error.
Actions that touch overlay mounts run serially in the parent process.
By default they act as barriers between the parallel actions around them:
no overlay action starts until every earlier planned action completed.
Request the aggressive policy with ``--parallel-policy aggressive`` to
enable it for both overlay and prime scheduling. In aggressive mode,
overlay-touching actions are only serialized in plan order, so a part's
overlay can start after its own pull and the earlier overlay layers ran,
without waiting for unrelated pulls or builds. Prime actions can also
start after their own stage instead of waiting for every stage, including
when skipped actions are omitted from execution. PRIME actions remain
chained in plan order, and other dependencies, such as project-variable
conflicts and prime cleanup, still apply. A free slot is also required.
This is experimental; prime
still reads the shared stage tree and writes the shared prime tree, and
if a parallel pull fails, an overlay already running in the parent process
is allowed to finish. In parallel runs, each dispatched action is labeled
with an execution slot: worker actions report slots numbered from 1, and
actions executed by the orchestrating process report slot 0. Action output
is only displayed when verbose output is requested; every output line is
prefixed with its slot label. Output from both workers and the parent
process, including logging and ``print()`` output issued by a
parent-process action, is streamed live as it arrives, and it is drained
before an action is reported complete and its slot can be reused. A line
that is not newline-terminated is released after a short pause in output,
while carriage-return progress redraws that keep arriving stay on a single
line.

Slots and the parallel policy can also be requested when executing actions
through the
:py:meth:`~craft_parts.lifecycle_manager.LifecycleManager.action_executor`
method. The overlay and prime policies can be set separately with its
``overlay_policy`` and ``prime_policy`` keyword arguments.
