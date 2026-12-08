# CrewAI Basic Agent

`BasicAgent.py` uses a CrewAI agent and task to generate 5–10 test cases for a
VWO login page. It connects to Groq through its OpenAI-compatible API.

## Requirements

- Python 3.10 or later, compatible with the CrewAI version you install
- A Groq API key and a model ID available to your Groq account

## Set up

Open a terminal in this directory:

```bash
cd Guru-WorkSpace/CrewAI
```

Create the virtual environment once:

```bash
python3 -m venv .venv
```

Activate it:

```bash
source .venv/bin/activate
```

Install the Python dependencies:

```bash
python -m pip install --upgrade pip
python -m pip install crewai python-dotenv
```

Create or update a `.env` file beside `BasicAgent.py` with your Groq settings:

```dotenv
GROQ_API_KEY=your-groq-api-key
GROQ_MODEL=your-groq-model-id
GROQ_BASE_URL=https://api.groq.com/openai/v1
```

Use a model ID currently available to your Groq account. Keep `.env` private;
never commit or share your API key.

## Run the agent

From this directory, run the script with the project's virtual environment:

```bash
.venv/bin/python BasicAgent.py
```

The script runs the CrewAI task and prints the generated test cases in the
terminal. It loads `.env` from the script's directory. If running it from
another directory, use the full paths to both the virtual environment's Python
and the script:

```bash
"/path/to/CrewAI/.venv/bin/python" "/path/to/CrewAI/BasicAgent.py"
```

The example task is currently written in `BasicAgent.py`. Edit its task
description and expected output to use a different feature or application.

## Troubleshooting

- **Missing required Groq connection variables:** Confirm all three `GROQ_*`
  settings are present in the `.env` beside `BasicAgent.py`.
- **Authentication or model error:** Check that the API key is valid and the
  model ID is enabled for your Groq account.
- **Module not found:** Install the packages into this project's environment:
  `.venv/bin/python -m pip install crewai python-dotenv`.
