-- A page's headings (h2 and h3 outside menus and footers): what an article covers, for the
-- brief's summary of the top articles. trafilatura's text loses headings that wrap their words
-- in other elements, which many WordPress themes do.
ALTER TABLE pages ADD COLUMN headings text[] NOT NULL DEFAULT '{}';
