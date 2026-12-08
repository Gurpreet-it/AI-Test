# LangChain Examples

This folder contains two small Python examples: one calls a local Ollama model through LangChain, and one calls NVIDIA's hosted API through the OpenAI Python client.

## Requirements

- Conda (Miniconda or Anaconda)
- Ollama and the `qwen3:14b` model for the local example
- An NVIDIA API key for the hosted example

Create and activate the Conda environment from this folder:

```bash
conda env create -f environment.yml
conda activate langchain-examples
```

## Local Ollama Example

Make sure Ollama is running, then download the model if needed:

```bash
ollama pull qwen3:14b
ollama serve
```

If the Ollama desktop app is already running, you do not need to start another `ollama serve` process. From the project root, run:

```bash
python src/001_Hello_LC.py
```

The script prompts for a question and prints the model's response. It connects to `http://localhost:11434` and currently selects `qwen3:14b` in the source.

## NVIDIA API Example

The NVIDIA script requires `NVIDIA_API_KEY` in the current shell environment. In macOS's default zsh, set it for the current terminal session and run the script:

```bash
export NVIDIA_API_KEY="your-nvidia-api-key"
python "src/Agent -Using-Nvidia.py"
```

The script sends a fixed sample prompt to `https://integrate.api.nvidia.com/v1` using `deepseek-ai/deepseek-v4-flash-0731`, then prints any reasoning returned by the API and the response. It reads the key from the process environment; it does not load `.env` automatically. Do not commit API keys.

## Environment

`environment.yml` installs Python and the packages imported by these examples. To add a dependency, update that file and recreate the environment or install the package into the active environment with `pip`.