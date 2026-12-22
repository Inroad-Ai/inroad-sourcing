"""First-party company-signal components: feed and article
parsing, date parsing, company aliases and the deterministic classifier.
Pure - no network, no database. The provider that fetches is
app/services/first_party_signals.py; a test enforces that nothing in this
package imports an HTTP client."""
