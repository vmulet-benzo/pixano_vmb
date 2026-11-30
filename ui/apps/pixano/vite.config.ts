import { ServerResponse } from "node:http";
import { sveltekit } from "@sveltejs/kit/vite";
import tailwindcss from "@tailwindcss/vite";
import { defineConfig, type ProxyOptions } from "vite";

import { pixanoAliases } from "./pixano-aliases.js";

const proxies_list = ["datasets", "io", "inference", "app", "app_models", "media", "views", "jobs"];

/** Where the dev server forwards the API: the Pixano server, on its default port. */
const apiProxy: ProxyOptions = {
  target: "http://127.0.0.1:7492",
  changeOrigin: true,
  secure: false,
};

/**
 * The import events stream, `GET /io/events`, listed ahead of the general rule below, which matches
 * it too: Vite applies the first rule that matches. The general rule streams it as it comes —
 * nothing buffers a proxied response — but loses it for good when the server restarts: the stream
 * the server was sending stays open to the browser and silent, and while the server is down the
 * rule answers 500, which an EventSource never retries. The page would then hear no import until it
 * is reloaded. This rule drops the browser's connection instead, in both cases, which an
 * EventSource retries, as it does when it reaches the server itself.
 */
const importEventsProxy: ProxyOptions = {
  ...apiProxy,
  configure: (proxy) => {
    proxy.on("error", (_error, _request, response) => {
      if (response instanceof ServerResponse) response.destroy();
    });
    proxy.on("proxyRes", (serverResponse, _request, response) => {
      serverResponse.on("close", () => {
        if (!response.writableEnded) response.destroy();
      });
    });
  },
};

export default defineConfig({
  plugins: [sveltekit(), tailwindcss()],
  resolve: {
    alias: pixanoAliases,
  },
  server: {
    proxy: {
      "^/io/events(?:[?]|$)": importEventsProxy,
      [`^/(?:${proxies_list.map((s) => `${s}`).join("|")})(?:[/?]|$).*`]: apiProxy,
    },
  },
});
