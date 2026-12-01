# CLI Reference

This page provides documentation for our command line tools.

## Commands

::: mkdocs-click
    :module: qfieldcloud_sdk.cli
    :command: cli

## Shell completion

`qfieldcloud-cli` supports tab completion of commands, options, and argument values (job types, roles, local directories, etc.) in bash (version 4.4 or later), zsh, and others.

To enable it, add the line for your shell to its configuration file, then start a new shell:

=== "bash"

    ```bash
    # in ~/.bashrc
    eval "$(_QFIELDCLOUD_CLI_COMPLETE=bash_source qfieldcloud-cli)"
    ```

=== "zsh"

    ```zsh
    # in ~/.zshrc
    eval "$(_QFIELDCLOUD_CLI_COMPLETE=zsh_source qfieldcloud-cli)"
    ```
