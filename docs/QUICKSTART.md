# 5-Minute Quickstart

Get running with Scrappy in 5 minutes. No fluff.

First time setting up a development tool?
Before you start, make sure you have Python and pip installed and are comfortable with a command line terminal. If not, no worries! Follow our **[Complete Beginner's Setup Guide](BEGINNERS.md)** to get everything you need.

## 1. Get API Keys (2 min)

Pick at least one:
- **Cerebras**: https://cloud.cerebras.ai
- **Groq**: https://console.groq.com
- **Gemini**: https://aistudio.google.com

Free access, trial credits and rate limits are set by each provider and can
depend on your plan, organization or project. Check the provider's current
limits (for example https://console.groq.com/docs/rate-limits,
https://inference-docs.cerebras.ai/support/rate-limits and
https://ai.google.dev/gemini-api/docs/rate-limits). Scrappy does not
guarantee any daily request allowance.

## 2. Install (1 min)

```bash
cd scrappy
pip install -e .
```

## 3. Set Keys (30 sec)

**Windows PowerShell:**
```powershell
$env:CEREBRAS_API_KEY = "your-key-here"
$env:GROQ_API_KEY = "your-key-here"
$env:GEMINI_API_KEY = "your-key-here"
```

**Mac/Linux:**
```bash
export CEREBRAS_API_KEY="your-key-here"
export GROQ_API_KEY="your-key-here"
export GEMINI_API_KEY="your-key-here"
```

## 4. Use It (30 sec)

```bash
# Go to any project
cd ~/my-project

# Start
scrappy --auto-explore
```

That's it. You're in.

---

## Essential Commands

**Ask anything:**
```
> How does the auth system work?
> What's the best way to add caching here?
```

**Plan a task:**
```
> /plan Add user authentication
```

**Let AI write code (with your approval):**
```
> /agent Fix the login bug
```

**Exit:**
```
> /quit
```

---

## What Just Happened?

- `--auto-explore` scanned your project and learned about it
- All your questions now include that context automatically
- The AI knows your tech stack, file structure, and patterns
- Responses are cached to save API quota

---

## Next Steps

- Type `/help` to see all commands
- Read [CLI.md](CLI.md) for full documentation
- Check [ARCHITECTURE.md](ARCHITECTURE.md) to understand the system

---

## Troubleshooting

**"Provider not available"**
→ API key not set. Check step 3.

**"No module named..."**
→ Run `pip install -e .` from the scrappy directory.

**Command not found: scrappy**
→ Run `pip install -e .` again, or use `python scrappy.py` to debug.
