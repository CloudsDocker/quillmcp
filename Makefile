.PHONY: test lint

test:
	uv run pytest
	@for s in calendar_assistant jira_assistant; do \
		echo "==> Testing servers/$$s"; \
		(cd servers/$$s && uv run pytest); \
	done

lint:
	uv run ruff check quillmcp tests
