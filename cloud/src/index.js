// Every request goes to one SlidePull container (so all visitors see the same recordings).
// Public: anyone with the link can use it (SLIDEPULL_PUBLIC=1).
import { Container, getContainer } from "@cloudflare/containers";

export class SlidePull extends Container {
  defaultPort = 8000;
  sleepAfter = "20m"; // after 20 idle minutes the container stops and its recordings are cleared

  constructor(ctx, env) {
    super(ctx, env);
    this.envVars = {
      SLIDEPULL_CLOUD: "1",
      SLIDEPULL_PUBLIC: "1", // open to anyone with the link
      SLIDEPULL_NO_BROWSER: "1",
      SLIDEPULL_UPLOAD_LIMIT_MB: "95", // Cloudflare caps request bodies at 100 MB
    };
  }
}

export default {
  async fetch(request, env) {
    return getContainer(env.SLIDEPULL, "main").fetch(request);
  },
};
