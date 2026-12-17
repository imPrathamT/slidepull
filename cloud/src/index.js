// Every request goes to one SlidePull container (so all visitors see the same recordings).
// The app itself checks the access key; SLIDEPULL_ACCESS_KEY is a Worker secret.
import { Container, getContainer } from "@cloudflare/containers";

export class SlidePull extends Container {
  defaultPort = 8000;
  sleepAfter = "2h"; // after 2 idle hours the container stops and its recordings are cleared

  constructor(ctx, env) {
    super(ctx, env);
    this.envVars = {
      SLIDEPULL_CLOUD: "1",
      SLIDEPULL_ACCESS_KEY: env.SLIDEPULL_ACCESS_KEY || "",
      SLIDEPULL_NO_BROWSER: "1",
    };
  }
}

export default {
  async fetch(request, env) {
    const key = env.SLIDEPULL_ACCESS_KEY || "";
    if (key.length < 16) {
      return new Response("SlidePull is not set up yet: add the SLIDEPULL_ACCESS_KEY secret to this Worker.",
        { status: 503, headers: { "content-type": "text/plain; charset=utf-8" } });
    }
    return getContainer(env.SLIDEPULL, "main").fetch(request);
  },
};
