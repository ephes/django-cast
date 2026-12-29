########
Tutorial
########

This tutorial will guide you through creating your first blog and podcast with Django Cast.

*******************
Your First Blog
*******************

After completing the :doc:`installation`, let's create your first blog.

Creating a Blog
===============

1. **Access the Wagtail Admin**

   Navigate to http://localhost:8000/cms/ and log in with your credentials.

2. **Navigate to Pages**

   Click on "Pages" in the sidebar and then on "Welcome to your new Wagtail site!", the
   start page that Wagtail created. If you already use Wagtail, choose the start page of
   your site instead. All other pages go below it: a page next to the start page belongs to
   no site, so it has no address and visitors get a "Page not found".

3. **Add a Blog**

   - Click "Add child page", the plus sign next to the title of the start page
   - Select "Blog" from the page type options
   - Fill in the fields. Only the title is required:

     - **Title**: Your blog's name (e.g., "My Tech Blog")
     - **Description**: Brief description of your blog
     - **Email**: Contact email
     - **Author**: Your name
     - **Slug**: The name in the address, on the "Promote" tab. Wagtail derives it from the
       title, here "my-tech-blog"

4. **Configure Blog Settings**

   - **Comments enabled**: Choose whether this blog permits comments
   - **Template base dir**: Choose a built-in theme (``bootstrap4`` or ``plain``)

5. **Publish**

   - Open the menu next to "Save draft" at the bottom and click "Publish"
   - Your blog is now accessible at ``http://localhost:8000/my-tech-blog/``

Creating Your First Post
========================

1. **Navigate to Your Blog**

   In the page tree, find your blog and click on it.

2. **Add a Post**

   - Click "Add child page". The form for a post opens directly, because a blog contains
     only posts

3. **Fill in Post Details**

   - **Title**: Your post title
   - **Slug**: URL slug (auto-generated from title), on the "Promote" tab
   - **Categories**: Select categories. Create them first under "Snippets" → "Post Categories"
   - **Tags**: Add relevant tags

4. **Add Content**

   The body field has two sections. Click the "+" button below "Body" to add each of them:

   **Overview Section**
     Brief summary that appears on the blog index page

   **Detail Section**
     Full article content that appears on the post page

   Click the "+" button inside a section to add:

   - **Paragraph**: Rich text content, including ``h2``, ``h3``, and ``h4`` headings
   - **Image**: Single responsive image
   - **Gallery with Layout**: Multiple images with lightbox
   - **Code**: Syntax-highlighted code blocks
   - **Video**: Embedded video files
   - **Audio**: Embedded audio with player
   - **Embed**: External content (YouTube, etc.)

   django-cast no longer provides a standalone Heading block. Add headings
   inside a Paragraph block with Wagtail's rich-text heading controls so the
   document level is explicit.

5. **Add Media**

   To add an image:

   - Click the "+" button in a content section
   - Choose "Image"
   - Upload or select an existing image
   - Fill in "Description" when you upload it. It becomes the alternative text for screen readers

6. **Preview and Publish**

   - Use "Preview" to see how your post looks
   - Click "Publish" when ready
   - Your post is now live!

***********************
Your First Podcast
***********************

Django Cast makes it easy to create a podcast with full iTunes support.

Creating a Podcast
==================

1. **Add a Podcast Page**

   - Open your start page under "Pages" again and click "Add child page"
   - Select "Podcast" from page types

2. **Configure Podcast Settings**

   Basic Information:

   - **Title**: Your podcast name
   - **Slug**: URL slug for the podcast
   - **Author**: Podcast host name
   - **Email**: Contact email
   - **Description**: Podcast description

   iTunes Settings:

   - **iTunes Artwork**: Upload 3000x3000px image

3. **Publish Your Podcast**

   Click "Publish" to create your podcast page.

Creating Your First Episode
===========================

1. **Upload the Audio**

   - Click "Audio" in the sidebar and then "Add audio"
   - Enter a title and choose your file (MP3, M4A, OGA, or OPUS)
   - The system reads the duration from the file. This needs ``ffprobe`` from ffmpeg; without
     it, the upload is refused with "Audio probing failed"
   - Each audio object can have multiple files in different formats

2. **Navigate to Your Podcast**

   Find your podcast in the page tree.

3. **Add an Episode**

   - Click "Add child page"
   - Select "Episode" from page types

4. **Episode Details**

   - **Title**: Episode title
   - **Podcast audio**: Select the audio you uploaded; drafts may omit it, but publishing requires it
   - **Keywords**: Episode-specific keywords
   - **Explicit**: Episode content rating:
     - **Yes**: Mark the episode as explicit
     - **No**: Mark the episode as not explicit
     - **Clean**: Mark an edited or censored version as clean
   - **Block**: Check to prevent iTunes distribution

5. **Add Show Notes and the Player**

   Use the body field to add:

   - Episode description (overview)
   - An **Audio** block with the same audio (detail): the built-in themes show a player
     only where the body contains one
   - Detailed show notes (detail)
   - Links and resources
   - Embedded images or code

6. **Add Chapters (Optional)**

   You can add chapter marks at any time:

   - Click "Audio" in the sidebar
   - Click your audio file
   - Add one chapter mark per line, for example ``00:05:30 Interview``

7. **Publish Episode**

   - Review all settings
   - Click "Publish"
   - Episode appears on podcast page and in RSS feed

********************
RSS Feed Setup
********************

Your podcast RSS feeds are generated from the podcast slug for each audio
format. For a podcast whose slug is ``my-podcast``, the URLs are:

- **MP3 Feed**: ``/cast/my-podcast/feed/podcast/mp3/rss.xml``
- **M4A Feed**: ``/cast/my-podcast/feed/podcast/m4a/rss.xml``
- **OGG Feed**: ``/cast/my-podcast/feed/podcast/oga/rss.xml``
- **OPUS Feed**: ``/cast/my-podcast/feed/podcast/opus/rss.xml``

The page ``/cast/my-podcast/feed/`` lists them for your visitors.

Each feed contains episodes with audio files in the corresponding format. Submit your preferred feed URL to podcast directories like Apple Podcasts, Spotify, etc.

Before you do that, open "Settings" → "Sites" in the admin and replace ``localhost`` with the
domain of your site, with port 443 for https. The links in the feeds use this address.

********************
Working with Media
********************

Images
======

- **Supported formats**: JPEG, PNG, AVIF, WebP, HEIC
- **Automatic optimization**: Responsive images using picture element
- **Organization**: Create collections for better management

Galleries
=========

1. Click "+" and select "Gallery with Layout"
2. Select multiple images
3. Choose layout:

   - **Web Component with Modal**: client-side lightbox
   - **HTMX based layout**: server-side rendered lightbox

Audio
=====

- **Formats**: Upload in any format, provide multiple for compatibility
- **Player**: Podlove Web Player with chapters and speed control
- **Transcripts**: Add VTT or JSON transcripts for accessibility

Video
=====

- **Upload**: Browser-compatible formats (MP4, WebM)
- **No conversion**: Upload videos in formats browsers can play
- **Embedding**: Use video block in content

*****************
Tips and Tricks
*****************

Content Organization
====================

- **Categories**: Use for major topic areas
- **Tags**: Use for specific topics

Theme Customization
===================

- Choose from the built-in themes (``bootstrap4`` and ``plain``)
- Install new themes via PyPI and add their settings (see :ref:`installing_themes`)
- Select theme in blog's "Template base dir" setting

.. _replace_welcome_page:

Replace the Welcome Page
========================

``http://localhost:8000/`` shows Wagtail's welcome page until you put a page of your own there:

1. Click "Pages" in the sidebar and then the heading "Pages" to open the root of the page tree
2. Click "Add child page", select "Home page", enter a title and add at least one block to
   the body. If the title is "Home", also change the slug on the "Promote" tab, for example to
   "start": the welcome page already uses "home", and Wagtail refuses the same slug twice
3. To send visitors straight to your blog instead, choose it under "Redirect to another
   page". The body still needs a block, but nobody sees it
4. Publish the page
5. Open "Settings" → "Sites" → "localhost", choose the new page as "Root page" and save
6. Move your blog and your podcast below the new page: open the menu next to their title and
   click "Move". Without that they have no address any more

Delete the welcome page only after that. Deleting the root page of a site also deletes the site.

*************
Next Steps
*************

- Explore :doc:`content/streamfield` for advanced content
- Learn about :doc:`features/themes` for customization
- Set up :doc:`features/comments` for engagement
- Configure :doc:`features/social-media` integration
- Deploy to production (see :doc:`operations/deployment`)
