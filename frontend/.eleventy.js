module.exports = function(eleventyConfig) {
    // Cache parsed Liquid templates. Without this, every include (about
    // 237k card_image.liquid includes per build) re-reads and re-parses the
    // file, which made the build ~10x slower.
    eleventyConfig.setLiquidOptions({ cache: true });
    eleventyConfig.addPassthroughCopy("commandernames.json");
    eleventyConfig.addPassthroughCopy("favicon-16x16.png");
    eleventyConfig.addPassthroughCopy("favicon-32x32.png");
    eleventyConfig.addPassthroughCopy("favicon.ico");
    eleventyConfig.addPassthroughCopy("android-chrome-192x192.png");
    eleventyConfig.addPassthroughCopy("android-chrome-512x512.png");
    eleventyConfig.addPassthroughCopy("apple-touch-icon.png");
    eleventyConfig.addPassthroughCopy("browserconfig.xml");
    eleventyConfig.addPassthroughCopy("mstile-150x150.png");
    eleventyConfig.addPassthroughCopy("safari-pinned-tab.svg");
    eleventyConfig.addPassthroughCopy("site.webmanifest");

};
  