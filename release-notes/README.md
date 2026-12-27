# Release notes

The text here goes on the GitHub release page, above the automatic
**Full Changelog** link.

- `beta.md`: the next beta, published by a push to `develop`.
- `stable.md`: the next stable version, published by a push to `main`. Sum up
  everything since the last stable version.

Before each release, replace the whole file with what is new. Don't add to the
old text and don't write a version number, because the page title has it.

If the file is missing, empty or still holds the notes of an earlier release,
nothing is published and the Release run fails with the reason. Write the notes
and push again.

## Style

Short and plain, for someone who uses the integration:

```markdown
## What's new

- **What changed, in a few words.** What that means for the user.

## Good to know

- Anything to watch out for. Leave this part out if there is nothing.
```
