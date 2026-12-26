import { defineConfig } from 'vite';
import vue from '@vitejs/plugin-vue';
import vuetify from 'vite-plugin-vuetify';

/** Keep only .woff2 for @mdi/font so the offline console stays well under marketplace size limits. */
function woff2OnlyMdi() {
  return {
    name: 'woff2-only-mdi',
    enforce: 'post',
    generateBundle(_options, bundle) {
      for (const fileName of Object.keys(bundle)) {
        if (/materialdesignicons-webfont.*\.(eot|ttf|woff)$/i.test(fileName)) {
          delete bundle[fileName];
        } else if (fileName.endsWith('.css') && bundle[fileName].type === 'asset') {
          const css = String(bundle[fileName].source);
          bundle[fileName].source = css.replace(
            /@font-face\{font-family:Material Design Icons;[^}]+\}/g,
            (block) => {
              const m = block.match(/url\(([^)]+\.woff2[^)]*)\)/i);
              return m
                ? `@font-face{font-family:Material Design Icons;src:url(${m[1]}) format("woff2");font-weight:400;font-style:normal}`
                : block;
            },
          );
        }
      }
    },
  };
}

export default defineConfig({
  base: './',
  plugins: [vue(), vuetify({ autoImport: true }), woff2OnlyMdi()],
  build: {
    outDir: '../views/console',
    emptyOutDir: true,
    assetsDir: 'assets',
    sourcemap: false,
    chunkSizeWarningLimit: 1200,
  },
});
