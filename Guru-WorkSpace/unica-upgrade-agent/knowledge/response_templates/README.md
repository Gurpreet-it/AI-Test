Response-file templates for silent installs.

You do not need to write these by hand. Every console-mode installer run through the agent is started with
`-r`, so InstallAnywhere records the answers. After the run the agent blanks the passwords, replaces the environment
values (install directory, database host, name, user, hostname, port) with placeholders, saves the result here as
installer.properties and <Product>.properties, and deletes the recording. From then on INSTALL_MODE=silent works for
that product, and full-automation mode becomes available.

The shipped files marked PLACEHOLDER are refused by the response-file check until a recorded template replaces them.
Review a recorded template once; it contains no passwords ({{DB_PASSWORD}} is filled at run time, mode 600, deleted after).

Templates are keyed by product, database and application server (installer.<db>.<appserver>.properties, <Product>.<db>.<appserver>.properties) with <Product>.properties as a fallback.

Placeholders: {{UNICA_HOME}}, {{PRODUCT_HOME}}, {{DB_TYPE}}, {{DB_HOST}}, {{DB_PORT}}, {{DB_NAME}}, {{DB_USER}}, {{DB_PASSWORD}},
{{APP_SERVER}}, {{DOMAIN}}, {{HOST}}, {{HTTP_PORT}}.
