// @ts-check
import { defineConfig } from 'astro/config';
import sitemap from '@astrojs/sitemap';

export default defineConfig({
  site: 'https://j4rviscmd.github.io',
  base: '/foresto',
  trailingSlash: 'always',
  integrations: [sitemap()],
});
