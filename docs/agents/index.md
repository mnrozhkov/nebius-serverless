# 🤖 Agents

Agents that start GPUs as tools. The agent decides when it needs a GPU. Our code decides everything that costs money or touches credentials, and cleans up whatever the agent leaves behind.

Each example folder stands alone: copy one folder to start your own agent. Its name starts with the API it uses.

<div class="grid cards" markdown>

-   :material-image-outline: **[Image agent with an endpoint](endpoints-image-agent.md)**

    ---

    `ns.Endpoint`: the agent starts a Sana endpoint, generates, looks at the image, and stops it. Every endpoint the run created is deleted at the end.

-   :material-image-multiple-outline: **[Image agent with a task](tasks-image-agent.md)**

    ---

    `ns.Task`: up to four keyframe options in one spot H100 job that stops by itself. A retried tool call starts no second job.

</div>
