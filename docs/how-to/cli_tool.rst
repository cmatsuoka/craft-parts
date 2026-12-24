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

Action output is still reported in plan order, and a failing action
stops the remaining actions and terminates the run with an error.
Actions that touch overlay mounts run serially in the parent process and
act as barriers between the parallel actions around them. Plans that
touch project variables automatically fall back to serial execution,
with a warning. In parallel runs, captured action output is only
displayed when verbose output is requested.

Slots can also be requested when executing actions through the
:py:meth:`~craft_parts.lifecycle_manager.LifecycleManager.action_executor`
method.
