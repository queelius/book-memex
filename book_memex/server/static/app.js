// book-memex web UI. Served at /static/app.js by `book-memex serve`.
// State
let books = [];
let currentBookId = null;
let currentPage = 1;
let booksPerPage = 48;
let totalBooks = 0;
let currentView = 'grid';
let currentFilter = 'all';
let currentViewName = null;  // Name of the view when filtering by view
let isSearching = false;
let availableViews = [];  // Cached list of views

// Initialize
document.addEventListener('DOMContentLoaded', () => {
    initTheme();
    loadStats();
    loadViews();
    restoreStateFromURL();
    loadBooks();
    setupEventListeners();
});

function initTheme() {
    const saved = localStorage.getItem('ebk_theme');
    if (saved === 'dark' || (!saved && window.matchMedia('(prefers-color-scheme: dark)').matches)) {
        document.documentElement.setAttribute('data-theme', 'dark');
    }
}

function toggleTheme() {
    const isDark = document.documentElement.getAttribute('data-theme') === 'dark';
    document.documentElement.setAttribute('data-theme', isDark ? 'light' : 'dark');
    localStorage.setItem('ebk_theme', isDark ? 'light' : 'dark');
}

function toggleSidebar() {
    document.getElementById('sidebar').classList.toggle('open');
    document.querySelector('.sidebar-overlay').classList.toggle('active');
}

function setupEventListeners() {
    // Search debouncing
    let searchTimeout;
    document.getElementById('search-input').addEventListener('input', (e) => {
        clearTimeout(searchTimeout);
        searchTimeout = setTimeout(() => {
            if (e.target.value.length >= 2) {
                isSearching = true;
                currentPage = 1;
                updateURL();
                searchBooks(e.target.value);
            } else if (e.target.value.length === 0) {
                isSearching = false;
                currentPage = 1;
                updateURL();
                loadBooks();
            }
        }, 300);
    });

    // Keyboard shortcuts
    document.addEventListener('keydown', (e) => {
        if (e.target.tagName === 'INPUT' || e.target.tagName === 'TEXTAREA') {
            if (e.key === 'Escape') e.target.blur();
            return;
        }
        if (e.key === '/') { e.preventDefault(); document.getElementById('search-input').focus(); }
        else if (e.key === 'Escape') { closeAllModals(); }
        else if (e.key === 'g') { setView('grid'); }
        else if (e.key === 'l') { setView('list'); }
        else if (e.key === 't') { setView('table'); }
    });

    // Browser back/forward
    window.addEventListener('popstate', () => {
        restoreStateFromURL();
        loadBooks();
    });
}

function updateURL() {
    const params = new URLSearchParams();
    if (currentPage > 1) params.set('page', currentPage);
    const searchQuery = document.getElementById('search-input').value;
    if (searchQuery) params.set('q', searchQuery);
    if (currentFilter !== 'all') params.set('filter', currentFilter);
    const language = document.getElementById('filter-language').value;
    const format = document.getElementById('filter-format').value;
    const rating = document.getElementById('filter-rating').value;
    if (language) params.set('language', language);
    if (format) params.set('format', format);
    if (rating) params.set('rating', rating);
    const sortField = document.getElementById('sort-field').value;
    const sortOrder = document.getElementById('sort-order').value;
    if (sortField !== 'title') params.set('sort', sortField);
    if (sortOrder !== 'asc') params.set('order', sortOrder);
    const newURL = params.toString() ? '?' + params.toString() : window.location.pathname;
    window.history.pushState({}, '', newURL);
}

function restoreStateFromURL() {
    const params = new URLSearchParams(window.location.search);
    currentPage = parseInt(params.get('page')) || 1;
    const searchQuery = params.get('q') || '';
    document.getElementById('search-input').value = searchQuery;
    isSearching = searchQuery.length >= 2;
    currentFilter = params.get('filter') || 'all';
    document.getElementById('filter-language').value = params.get('language') || '';
    document.getElementById('filter-format').value = params.get('format') || '';
    document.getElementById('filter-rating').value = params.get('rating') || '';
    document.getElementById('sort-field').value = params.get('sort') || 'title';
    document.getElementById('sort-order').value = params.get('order') || 'asc';
    updateNavItems();
}

let libraryStats = null;

async function loadStats() {
    try {
        const response = await fetch('/api/stats');
        libraryStats = await response.json();

        document.getElementById('stat-books').textContent = libraryStats.total_books;
        document.getElementById('stat-authors').textContent = libraryStats.total_authors;
        document.getElementById('stat-files').textContent = libraryStats.total_files;
        document.getElementById('stat-storage').textContent = libraryStats.total_size_mb.toFixed(1) + ' MB';

        // Update sidebar counts
        document.getElementById('count-all').textContent = libraryStats.total_books;
        document.getElementById('count-favorites').textContent = libraryStats.favorites_count;
        document.getElementById('count-reading').textContent = libraryStats.reading_count;
        document.getElementById('count-completed').textContent = libraryStats.completed_count;

        // Populate dropdowns
        const langSelect = document.getElementById('filter-language');
        libraryStats.languages.forEach(lang => {
            const opt = document.createElement('option');
            opt.value = lang;
            opt.textContent = lang.toUpperCase();
            langSelect.appendChild(opt);
        });

        const formatSelect = document.getElementById('filter-format');
        libraryStats.formats.forEach(fmt => {
            const opt = document.createElement('option');
            opt.value = fmt;
            opt.textContent = fmt.toUpperCase();
            formatSelect.appendChild(opt);
        });
    } catch (error) {
        console.error('Error loading stats:', error);
    }
}

function buildQueryParams() {
    const params = new URLSearchParams();
    const offset = (currentPage - 1) * booksPerPage;
    params.append('limit', booksPerPage);
    params.append('offset', offset);

    // Sidebar filter
    if (currentFilter === 'favorites') params.append('favorite', 'true');
    if (currentFilter === 'reading') params.append('reading_status', 'reading');
    if (currentFilter === 'completed') params.append('reading_status', 'completed');

    const language = document.getElementById('filter-language').value;
    const format = document.getElementById('filter-format').value;
    const rating = document.getElementById('filter-rating').value;
    if (language) params.append('language', language);
    if (format) params.append('format_filter', format);
    if (rating) params.append('rating', rating);

    const sortField = document.getElementById('sort-field').value;
    const sortOrder = document.getElementById('sort-order').value;
    params.append('sort', sortField);
    params.append('order', sortOrder);

    return params.toString();
}

async function loadBooks() {
    const loading = document.getElementById('loading');
    const container = document.getElementById('book-container');
    const emptyState = document.getElementById('empty-state');

    loading.style.display = 'flex';
    container.innerHTML = '';
    emptyState.style.display = 'none';

    try {
        const queryParams = buildQueryParams();
        const response = await fetch('/api/books?' + queryParams);
        const data = await response.json();

        books = data.items;
        totalBooks = data.total;

        if (books.length === 0) {
            emptyState.style.display = 'block';
        } else {
            renderBooks();
        }
        updatePagination();
        updateResultsInfo();
        updateNavCounts();
    } catch (error) {
        showError('Failed to load books: ' + error.message);
    } finally {
        loading.style.display = 'none';
    }
}

async function searchBooks(query) {
    const loading = document.getElementById('loading');
    const container = document.getElementById('book-container');
    const emptyState = document.getElementById('empty-state');

    loading.style.display = 'flex';
    container.innerHTML = '';
    emptyState.style.display = 'none';

    try {
        const response = await fetch('/api/search?q=' + encodeURIComponent(query));
        books = await response.json();
        totalBooks = books.length;

        if (books.length === 0) {
            emptyState.style.display = 'block';
        } else {
            renderBooks();
        }
        updateResultsInfo();
        document.getElementById('pagination').innerHTML = '';
    } catch (error) {
        showError('Search failed: ' + error.message);
    } finally {
        loading.style.display = 'none';
    }
}

function renderBooks() {
    const container = document.getElementById('book-container');
    if (currentView === 'grid') {
        container.innerHTML = '<div class="book-grid">' + books.map(renderGridCard).join('') + '</div>';
    } else if (currentView === 'list') {
        container.innerHTML = '<div class="book-list">' + books.map(renderListItem).join('') + '</div>';
    } else {
        container.innerHTML = renderTable();
    }
}

function renderGridCard(book) {
    const author = book.authors.join(', ') || 'Unknown Author';
    const rating = book.rating ? '&#9733;'.repeat(Math.round(book.rating)) : '';
    return '<div class="book-card" data-action="showBookDetails" data-arg="' + book.id + '">' +
        '<div class="book-cover">' +
            (book.cover_path ?
                '<img src="/api/books/' + book.id + '/cover" alt="" loading="lazy" data-onerror="cover-placeholder">' :
                '<div class="book-cover-placeholder">&#128214;</div>') +
            (book.favorite ? '<span class="book-favorite">&#11088;</span>' : '') +
        '</div>' +
        '<div class="book-info">' +
            '<div class="book-title">' + escapeHtml(book.title) + '</div>' +
            '<div class="book-author">' + escapeHtml(author) + '</div>' +
            '<div class="book-meta">' +
                book.files.map(f => '<span class="badge badge-format">' + escapeHtml(f.format.toUpperCase()) + '</span>').join('') +
                (book.language ? '<span class="badge badge-language">' + escapeHtml(book.language.toUpperCase()) + '</span>' : '') +
            '</div>' +
            (rating ? '<div class="book-rating">' + rating + '</div>' : '') +
        '</div>' +
    '</div>';
}

function renderListItem(book) {
    const author = book.authors.join(', ') || 'Unknown Author';
    return '<div class="book-list-item" data-action="showBookDetails" data-arg="' + book.id + '">' +
        '<div class="book-list-cover">' +
            (book.cover_path ? '<img src="/api/books/' + book.id + '/cover" alt="" loading="lazy">' : '') +
        '</div>' +
        '<div class="book-list-info">' +
            '<div class="book-list-title">' + (book.favorite ? '&#11088; ' : '') + escapeHtml(book.title) + '</div>' +
            '<div class="book-list-author">' + escapeHtml(author) + '</div>' +
            '<div class="book-list-meta">' +
                (book.publication_date ? '<span>&#128197; ' + escapeHtml(book.publication_date) + '</span>' : '') +
                (book.language ? '<span>&#127760; ' + escapeHtml(book.language.toUpperCase()) + '</span>' : '') +
                book.files.map(f => '<span>&#128196; ' + escapeHtml(f.format.toUpperCase()) + '</span>').join('') +
                (book.rating ? '<span>&#11088; ' + escapeHtml(book.rating) + '</span>' : '') +
            '</div>' +
        '</div>' +
    '</div>';
}

function renderTable() {
    return '<table class="book-table">' +
        '<thead><tr>' +
            '<th>Title</th>' +
            '<th>Author</th>' +
            '<th>Year</th>' +
            '<th>Format</th>' +
            '<th>Rating</th>' +
        '</tr></thead>' +
        '<tbody>' +
        books.map(book => '<tr>' +
            '<td><span class="table-title" data-action="showBookDetails" data-arg="' + book.id + '">' +
                (book.favorite ? '&#11088; ' : '') + escapeHtml(book.title) + '</span></td>' +
            '<td>' + escapeHtml(book.authors.join(', ') || '-') + '</td>' +
            '<td>' + escapeHtml(book.publication_date ? book.publication_date.substring(0,4) : '-') + '</td>' +
            '<td>' + escapeHtml(book.files.map(f => f.format.toUpperCase()).join(', ')) + '</td>' +
            '<td>' + (book.rating ? '&#9733;'.repeat(Math.round(book.rating)) : '-') + '</td>' +
        '</tr>').join('') +
        '</tbody></table>';
}

function setView(view) {
    currentView = view;
    document.querySelectorAll('.header-actions .icon-btn').forEach(b => b.classList.remove('active'));
    document.getElementById('view-' + view).classList.add('active');
    renderBooks();
}

function setFilter(filter) {
    currentFilter = filter;
    currentViewName = null;  // Clear view selection
    currentPage = 1;
    updateNavItems();
    updateViewNavItems();
    updateURL();
    loadBooks();
    if (window.innerWidth < 1024) toggleSidebar();
}

function updateNavItems() {
    document.querySelectorAll('.nav-item[data-filter]').forEach(item => {
        item.classList.toggle('active', item.dataset.filter === currentFilter);
    });
}

function updateNavCounts() {
    // Update counts from cached stats
    if (libraryStats) {
        document.getElementById('count-all').textContent = libraryStats.total_books;
        document.getElementById('count-favorites').textContent = libraryStats.favorites_count;
        document.getElementById('count-reading').textContent = libraryStats.reading_count;
        document.getElementById('count-completed').textContent = libraryStats.completed_count;
    }
}

// Views management
async function loadViews() {
    try {
        const response = await fetch('/api/views');
        if (response.ok) {
            availableViews = await response.json();
            renderViewsList();
        }
    } catch (error) {
        console.error('Failed to load views:', error);
        document.getElementById('views-list').innerHTML =
            '<div class="nav-item u-muted">Failed to load views</div>';
    }
}

function renderViewsList() {
    const container = document.getElementById('views-list');

    // Filter to only show user-defined views (not built-ins which are in Library section)
    const userViews = availableViews.filter(v => !v.builtin);

    if (userViews.length === 0) {
        container.innerHTML = '<div class="nav-item u-muted-italic">No custom views</div>';
        return;
    }

    container.innerHTML = userViews.map(view => `
        <div class="nav-item ${currentFilter === 'view' && currentViewName === view.name ? 'active' : ''}"
             data-view="${escapeHtml(view.name)}"
             data-action="setViewFilter"
             title="${escapeHtml(view.description || '')}">
            <span class="nav-item-icon">&#128209;</span>
            ${escapeHtml(view.name)}
            ${view.count !== null ? `<span class="nav-item-count">${escapeHtml(view.count)}</span>` : ''}
        </div>
    `).join('');
}

async function setViewFilter(viewName) {
    currentFilter = 'view';
    currentViewName = viewName;
    currentPage = 1;
    updateNavItems();
    updateViewNavItems();
    updateURL();

    // Load books from the view
    try {
        const response = await fetch(`/api/views/${encodeURIComponent(viewName)}/books?limit=${booksPerPage}&offset=${(currentPage-1)*booksPerPage}`);
        if (response.ok) {
            const data = await response.json();
            books = data.items;
            totalBooks = data.total;
            renderBooks();
            updateResultsInfo();
        } else {
            showNotification('Failed to load view', 'error');
        }
    } catch (error) {
        console.error('Failed to load view:', error);
        showNotification('Failed to load view', 'error');
    }

    if (window.innerWidth < 1024) toggleSidebar();
}

function updateViewNavItems() {
    document.querySelectorAll('.nav-item[data-view]').forEach(item => {
        item.classList.toggle('active', currentFilter === 'view' && item.dataset.view === currentViewName);
    });
}

function updateResultsInfo() {
    const info = document.getElementById('results-info');
    if (isSearching) {
        info.textContent = totalBooks + ' results found';
    } else if (currentFilter === 'view' && currentViewName) {
        const start = (currentPage - 1) * booksPerPage + 1;
        const end = Math.min(currentPage * booksPerPage, totalBooks);
        info.textContent = `View: ${currentViewName} - Showing ${start}-${end} of ${totalBooks} books`;
    } else {
        const start = (currentPage - 1) * booksPerPage + 1;
        const end = Math.min(currentPage * booksPerPage, totalBooks);
        info.textContent = 'Showing ' + start + '-' + end + ' of ' + totalBooks + ' books';
    }
}

function updatePagination() {
    const pagination = document.getElementById('pagination');
    const totalPages = Math.ceil(totalBooks / booksPerPage);

    if (totalPages <= 1) {
        pagination.innerHTML = '';
        return;
    }

    let html = '<button class="page-btn" data-action="goToPage" data-arg="' + (currentPage - 1) + '" ' +
               (currentPage === 1 ? 'disabled' : '') + '>&#8592; Prev</button>';

    const start = Math.max(1, currentPage - 2);
    const end = Math.min(totalPages, currentPage + 2);

    if (start > 1) html += '<button class="page-btn" data-action="goToPage" data-arg="1">1</button>';
    if (start > 2) html += '<span class="page-info">...</span>';

    for (let i = start; i <= end; i++) {
        html += '<button class="page-btn' + (i === currentPage ? ' active' : '') + '" data-action="goToPage" data-arg="' + i + '">' + i + '</button>';
    }

    if (end < totalPages - 1) html += '<span class="page-info">...</span>';
    if (end < totalPages) html += '<button class="page-btn" data-action="goToPage" data-arg="' + totalPages + '">' + totalPages + '</button>';

    html += '<button class="page-btn" data-action="goToPage" data-arg="' + (currentPage + 1) + '" ' +
            (currentPage === totalPages ? 'disabled' : '') + '>Next &#8594;</button>';

    pagination.innerHTML = html;
}

function goToPage(page) {
    const totalPages = Math.ceil(totalBooks / booksPerPage);
    if (page < 1 || page > totalPages) return;
    currentPage = page;
    updateURL();
    loadBooks();
    window.scrollTo({ top: 0, behavior: 'smooth' });
}

function applyFilters() {
    currentPage = 1;
    updateURL();
    loadBooks();
}

function clearFilters() {
    document.getElementById('sort-field').value = 'title';
    document.getElementById('sort-order').value = 'asc';
    document.getElementById('filter-language').value = '';
    document.getElementById('filter-format').value = '';
    document.getElementById('filter-rating').value = '';
    document.getElementById('search-input').value = '';
    currentFilter = 'all';
    isSearching = false;
    currentPage = 1;
    updateNavItems();
    updateURL();
    loadBooks();
}

async function showBookDetails(bookId) {
    try {
        const response = await fetch('/api/books/' + bookId);
        const book = await response.json();

        document.getElementById('details-title').textContent = book.title;

        let html = '';

        if (book.cover_path) {
            html += '<div class="modal-cover"><img src="/api/books/' + book.id + '/cover" alt="" data-onerror="hide"></div>';
        }

        if (book.files && book.files.length > 0) {
            // If the primary file is a readable format (epub/pdf),
            // surface a prominent "Read in browser" link that opens
            // the Phase 3 reader at /read/{book_id}.
            const readable = book.files.find(f => ['epub', 'pdf'].includes(f.format.toLowerCase()));
            if (readable) {
                html += '<div class="detail-section"><div class="detail-label">Read</div><div class="detail-tags">' +
                    '<a href="/read/' + book.id + '" class="file-btn u-read-btn">' +
                    '&#128214; Open in reader</a></div></div>';
            }
            html += '<div class="detail-section"><div class="detail-label">Download</div><div class="detail-tags">' +
                book.files.map(f =>
                    '<a href="/api/books/' + book.id + '/files/' + encodeURIComponent(f.format.toLowerCase()) + '" target="_blank" class="file-btn">' +
                    '&#128196; ' + escapeHtml(f.format.toUpperCase()) + ' <span class="u-dim">(' + formatBytes(f.size_bytes) + ')</span></a>'
                ).join('') + '</div></div>';
        }

        if (book.authors && book.authors.length > 0) {
            html += '<div class="detail-section"><div class="detail-label">Authors</div><div class="detail-value">' + escapeHtml(book.authors.join(', ')) + '</div></div>';
        }

        if (book.subtitle) {
            html += '<div class="detail-section"><div class="detail-label">Subtitle</div><div class="detail-value">' + escapeHtml(book.subtitle) + '</div></div>';
        }

        if (book.description) {
            html += '<div class="detail-section"><div class="detail-label">Description</div><div class="detail-value">' + sanitizeDescription(book.description) + '</div></div>';
        }

        const meta = [];
        if (book.publisher) meta.push('Publisher: ' + escapeHtml(book.publisher));
        if (book.publication_date) meta.push('Published: ' + escapeHtml(book.publication_date));
        if (book.language) meta.push('Language: ' + escapeHtml(book.language.toUpperCase()));
        if (book.rating) meta.push('Rating: ' + '&#9733;'.repeat(Math.round(book.rating)) + ' (' + escapeHtml(book.rating) + '/5)');
        if (book.reading_status) meta.push('Status: ' + escapeHtml(book.reading_status));

        if (meta.length > 0) {
            html += '<div class="detail-section"><div class="detail-label">Details</div><div class="detail-value">' + meta.join(' &bull; ') + '</div></div>';
        }

        if (book.subjects && book.subjects.length > 0) {
            html += '<div class="detail-section"><div class="detail-label">Subjects</div><div class="detail-tags">' +
                book.subjects.map(s => '<span class="tag">' + escapeHtml(s) + '</span>').join('') + '</div></div>';
        }

        if (book.tags && book.tags.length > 0) {
            html += '<div class="detail-section"><div class="detail-label">Tags</div><div class="detail-tags">' +
                book.tags.map(t => '<span class="tag">' + escapeHtml(t) + '</span>').join('') + '</div></div>';
        }

        html += '<div class="u-mt-24"><button class="btn btn-primary" data-action="editFromDetails" data-arg="' + book.id + '">&#9998; Edit Metadata</button></div>';

        document.getElementById('details-body').innerHTML = html;
        document.getElementById('details-modal').classList.add('active');
    } catch (error) {
        showError('Failed to load book details: ' + error.message);
    }
}

async function editBook(bookId) {
    currentBookId = bookId;
    try {
        const response = await fetch('/api/books/' + bookId);
        const book = await response.json();

        document.getElementById('edit-book-id').value = book.id;
        document.getElementById('edit-title').value = book.title || '';
        document.getElementById('edit-subtitle').value = book.subtitle || '';
        document.getElementById('edit-language').value = book.language || '';
        document.getElementById('edit-publisher').value = book.publisher || '';
        document.getElementById('edit-publication-date').value = book.publication_date || '';
        document.getElementById('edit-description').value = book.description || '';
        document.getElementById('edit-rating').value = book.rating || '';
        document.getElementById('edit-status').value = book.reading_status || 'unread';
        document.getElementById('edit-favorite').checked = book.favorite || false;
        document.getElementById('edit-tags').value = (book.tags || []).join(', ');

        document.getElementById('edit-modal').classList.add('active');
    } catch (error) {
        showError('Failed to load book: ' + error.message);
    }
}

async function saveBook(event) {
    event.preventDefault();
    const bookId = document.getElementById('edit-book-id').value;
    const tags = document.getElementById('edit-tags').value.split(',').map(t => t.trim()).filter(t => t);

    const update = {
        title: document.getElementById('edit-title').value,
        subtitle: document.getElementById('edit-subtitle').value,
        language: document.getElementById('edit-language').value,
        publisher: document.getElementById('edit-publisher').value,
        publication_date: document.getElementById('edit-publication-date').value,
        description: document.getElementById('edit-description').value,
        rating: parseFloat(document.getElementById('edit-rating').value) || null,
        reading_status: document.getElementById('edit-status').value,
        favorite: document.getElementById('edit-favorite').checked,
        tags: tags
    };

    try {
        const response = await fetch('/api/books/' + bookId, {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(update)
        });
        if (!response.ok) throw new Error('Failed to update book');
        closeModal('edit-modal');
        showSuccess('Book updated successfully');
        refreshBooks();
    } catch (error) {
        showError('Failed to save changes: ' + error.message);
    }
}

async function deleteBook() {
    if (!confirm('Are you sure you want to delete this book?')) return;
    const bookId = currentBookId;
    const deleteFiles = confirm('Also delete files from disk?');

    try {
        const response = await fetch('/api/books/' + bookId + '?delete_files=' + deleteFiles, { method: 'DELETE' });
        if (!response.ok) throw new Error('Failed to delete book');
        closeModal('edit-modal');
        showSuccess('Book deleted successfully');
        refreshBooks();
    } catch (error) {
        showError('Failed to delete book: ' + error.message);
    }
}

function showImportModal() {
    // Reset modal state
    document.getElementById('import-progress').style.display = 'none';
    document.getElementById('import-results').style.display = 'none';
    document.querySelectorAll('.tab-content').forEach(t => t.style.display = '');
    document.querySelectorAll('.tabs').forEach(t => t.style.display = '');
    switchImportTab('file');
    document.getElementById('import-modal').classList.add('active');
    if (window.innerWidth < 1024) toggleSidebar();
}

function switchImportTab(tabName) {
    // Update tab buttons
    document.querySelectorAll('.tabs .tab').forEach(t => t.classList.remove('active'));
    document.querySelector(`.tabs .tab[data-arg="${tabName}"]`).classList.add('active');

    // Update tab content
    document.querySelectorAll('.tab-content').forEach(t => t.classList.remove('active'));
    document.getElementById('import-tab-' + tabName).classList.add('active');
}

function showImportProgress(text) {
    document.querySelectorAll('.tab-content').forEach(t => t.style.display = 'none');
    document.querySelectorAll('.tabs').forEach(t => t.style.display = 'none');
    document.getElementById('import-progress-text').textContent = text;
    document.getElementById('import-progress').style.display = 'block';
    document.getElementById('import-results').style.display = 'none';
}

// One imported book's response -> the counts showImportResults shows.
function singleImportResult(book) {
    const o = (book && book.import_outcome) || 'imported';
    return {
        total: 1,
        imported: (o === 'imported' || o === 'added_format') ? 1 : 0,
        duplicates: o === 'duplicate' ? 1 : 0,
        archived: o === 'archived_duplicate' ? 1 : 0,
        failed: 0,
        errors: []
    };
}

function showImportResults(results, type) {
    document.getElementById('import-progress').style.display = 'none';
    const resultsDiv = document.getElementById('import-results');

    let html = '<div class="detail-section">';
    if (results.imported > 0) {
        html += `<div class="alert alert-success">Successfully imported ${results.imported} of ${results.total} books</div>`;
    }
    if (results.duplicates > 0) {
        html += `<div class="alert alert-info">${results.duplicates} already in the library</div>`;
    }
    if (results.archived > 0) {
        html += `<div class="alert alert-info">${results.archived} belong to archived (soft-deleted) books; restore those books to see them</div>`;
    }
    if (results.failed > 0) {
        html += `<div class="alert alert-error">${results.failed} books failed to import</div>`;
    }
    if (results.errors && results.errors.length > 0) {
        html += '<div class="detail-label">Errors</div>';
        html += '<ul class="u-error-list">';
        results.errors.slice(0, 10).forEach(err => {
            html += `<li>${escapeHtml(err)}</li>`;
        });
        if (results.errors.length > 10) {
            html += `<li>...and ${results.errors.length - 10} more errors</li>`;
        }
        html += '</ul>';
    }
    html += '</div>';
    html += '<div class="btn-group">';
    html += '<button class="btn btn-primary" data-action="closeImportAndRefresh">Done</button>';
    html += '</div>';

    resultsDiv.innerHTML = html;
    resultsDiv.style.display = 'block';
}

async function importSingleFile(event) {
    event.preventDefault();
    const fileInput = document.getElementById('import-file');
    const file = fileInput.files[0];
    if (!file) { showError('Please select a file'); return; }

    showImportProgress('Importing ' + file.name + '...');

    const formData = new FormData();
    formData.append('file', file);
    formData.append('extract_text', document.getElementById('import-extract-text').checked);
    formData.append('extract_cover', document.getElementById('import-extract-cover').checked);

    try {
        const response = await fetch('/api/books/import', { method: 'POST', body: formData });
        if (!response.ok) {
            const error = await response.json();
            throw new Error(error.detail || 'Import failed');
        }
        showImportResults(singleImportResult(await response.json()), 'file');
        document.getElementById('import-form-file').reset();
    } catch (error) {
        showImportResults({ total: 1, imported: 0, failed: 1, errors: [error.message] }, 'file');
    }
}

async function importFolder(event) {
    event.preventDefault();
    const folderPath = document.getElementById('import-folder-path').value.trim();
    if (!folderPath) { showError('Please enter a folder path'); return; }

    showImportProgress('Scanning folder for ebooks...');

    const data = {
        folder_path: folderPath,
        recursive: document.getElementById('import-folder-recursive').checked,
        extensions: document.getElementById('import-folder-extensions').value.trim() || 'pdf,epub,mobi,azw3,txt',
        limit: document.getElementById('import-folder-limit').value || null,
        extract_text: document.getElementById('import-folder-extract-text').checked,
        extract_cover: document.getElementById('import-folder-extract-cover').checked
    };

    try {
        const response = await fetch('/api/books/import/folder', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(data)
        });
        if (!response.ok) {
            const error = await response.json();
            throw new Error(error.detail || 'Folder import failed');
        }
        const results = await response.json();
        showImportResults(results, 'folder');
        document.getElementById('import-form-folder').reset();
    } catch (error) {
        showImportResults({ total: 0, imported: 0, failed: 0, errors: [error.message] }, 'folder');
    }
}

async function importCalibre(event) {
    event.preventDefault();
    const calibrePath = document.getElementById('import-calibre-path').value.trim();
    if (!calibrePath) { showError('Please enter a Calibre library path'); return; }

    showImportProgress('Importing from Calibre library...');

    const data = {
        calibre_path: calibrePath,
        limit: document.getElementById('import-calibre-limit').value || null
    };

    try {
        const response = await fetch('/api/books/import/calibre', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(data)
        });
        if (!response.ok) {
            const error = await response.json();
            throw new Error(error.detail || 'Calibre import failed');
        }
        const results = await response.json();
        showImportResults(results, 'calibre');
        document.getElementById('import-form-calibre').reset();
    } catch (error) {
        showImportResults({ total: 0, imported: 0, failed: 0, errors: [error.message] }, 'calibre');
    }
}

async function importFromURL(event) {
    event.preventDefault();
    const url = document.getElementById('import-url').value.trim();
    if (!url) { showError('Please enter a URL'); return; }

    showImportProgress('Downloading and importing from URL...');

    const data = {
        url: url,
        extract_text: document.getElementById('import-url-extract-text').checked,
        extract_cover: document.getElementById('import-url-extract-cover').checked
    };

    try {
        const response = await fetch('/api/books/import/url', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(data)
        });
        if (!response.ok) {
            const error = await response.json();
            throw new Error(error.detail || 'URL import failed');
        }
        showImportResults(singleImportResult(await response.json()), 'url');
        document.getElementById('import-form-url').reset();
    } catch (error) {
        showImportResults({ total: 1, imported: 0, failed: 1, errors: [error.message] }, 'url');
    }
}

async function importFromOPDS(event) {
    event.preventDefault();
    const opdsUrl = document.getElementById('import-opds-url').value.trim();
    if (!opdsUrl) { showError('Please enter an OPDS catalog URL'); return; }

    showImportProgress('Fetching OPDS catalog...');

    const data = {
        opds_url: opdsUrl,
        limit: document.getElementById('import-opds-limit').value || null,
        extract_text: document.getElementById('import-opds-extract-text').checked,
        extract_cover: document.getElementById('import-opds-extract-cover').checked
    };

    try {
        const response = await fetch('/api/books/import/opds', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(data)
        });
        if (!response.ok) {
            const error = await response.json();
            throw new Error(error.detail || 'OPDS import failed');
        }
        const results = await response.json();
        showImportResults(results, 'opds');
        document.getElementById('import-form-opds').reset();
    } catch (error) {
        showImportResults({ total: 0, imported: 0, failed: 0, errors: [error.message] }, 'opds');
    }
}

async function importFromISBN(event) {
    event.preventDefault();
    const isbn = document.getElementById('import-isbn').value.trim();
    if (!isbn) { showError('Please enter an ISBN'); return; }

    showImportProgress('Looking up ISBN...');

    const data = { isbn: isbn };

    try {
        const response = await fetch('/api/books/import/isbn', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(data)
        });
        if (!response.ok) {
            const error = await response.json();
            throw new Error(error.detail || 'ISBN lookup failed');
        }
        showImportResults({ total: 1, imported: 1, failed: 0, errors: [] }, 'isbn');
        document.getElementById('import-form-isbn').reset();
    } catch (error) {
        showImportResults({ total: 1, imported: 0, failed: 1, errors: [error.message] }, 'isbn');
    }
}

function closeModal(modalId) {
    document.getElementById(modalId).classList.remove('active');
}

function closeAllModals() {
    document.querySelectorAll('.modal.active').forEach(m => m.classList.remove('active'));
}

function refreshBooks() {
    loadBooks();
    loadStats();
}

function showError(message) {
    const container = document.getElementById('message-container');
    container.innerHTML = '<div class="alert alert-error">&#9888; ' + escapeHtml(message) + '</div>';
    setTimeout(() => container.innerHTML = '', 5000);
}

function showSuccess(message) {
    const container = document.getElementById('message-container');
    container.innerHTML = '<div class="alert alert-success">&#9989; ' + escapeHtml(message) + '</div>';
    setTimeout(() => container.innerHTML = '', 3000);
}

function escapeHtml(text) {
    // Safe for text nodes and quoted attribute values. Book metadata
    // comes from EPUB/PDF files and remote feeds, so every value that
    // reaches innerHTML goes through here (book-B-B3).
    if (text === null || text === undefined) return '';
    return String(text)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

// Book descriptions often carry simple HTML (paragraphs, emphasis).
// Keep a small allowlist of formatting tags with no attributes and
// turn everything else into text. DOMParser builds an inert document:
// nothing in it runs or loads while it is being parsed.
const DESCRIPTION_TAGS = new Set(['P', 'BR', 'B', 'I', 'EM', 'STRONG', 'UL', 'OL', 'LI', 'BLOCKQUOTE']);
const DESCRIPTION_DROP = new Set(['SCRIPT', 'STYLE', 'TEMPLATE', 'IFRAME', 'OBJECT', 'EMBED', 'NOSCRIPT', 'SVG', 'MATH']);
function sanitizeDescription(raw) {
    const doc = new DOMParser().parseFromString(String(raw), 'text/html');
    const out = document.createElement('div');
    (function copy(src, dest) {
        for (const node of Array.from(src.childNodes)) {
            if (node.nodeType === Node.TEXT_NODE) {
                dest.appendChild(document.createTextNode(node.textContent));
            } else if (node.nodeType === Node.ELEMENT_NODE) {
                if (DESCRIPTION_TAGS.has(node.tagName)) {
                    const el = document.createElement(node.tagName.toLowerCase());
                    copy(node, el);
                    dest.appendChild(el);
                } else if (!DESCRIPTION_DROP.has(node.tagName)) {
                    copy(node, dest);
                }
            }
        }
    })(doc.body, out);
    return out.innerHTML;
}

function formatBytes(bytes) {
    if (!bytes) return '0 B';
    const k = 1024;
    const sizes = ['B', 'KB', 'MB', 'GB'];
    const i = Math.floor(Math.log(bytes) / Math.log(k));
    return (bytes / Math.pow(k, i)).toFixed(1) + ' ' + sizes[i];
}

// ---------------------------------------------------------------------------
// Event delegation. The page has no inline event handlers (onclick=, ...), so
// the Content-Security-Policy can forbid inline script: script-src 'self'.
// Elements name an action with data-action / data-submit / data-change, and
// images name an error fallback with data-onerror.
// ---------------------------------------------------------------------------
const CLICK_ACTIONS = {
    toggleSidebar: () => toggleSidebar(),
    setFilter: (arg) => setFilter(arg),
    showImportModal: () => showImportModal(),
    refreshBooks: () => refreshBooks(),
    setView: (arg) => setView(arg),
    toggleTheme: () => toggleTheme(),
    clearFilters: () => clearFilters(),
    closeModal: (arg) => closeModal(arg),
    deleteBook: () => deleteBook(),
    switchImportTab: (arg) => switchImportTab(arg),
    showBookDetails: (arg) => showBookDetails(Number(arg)),
    setViewFilter: (arg, el) => setViewFilter(el.dataset.view),
    goToPage: (arg) => goToPage(Number(arg)),
    editFromDetails: (arg) => { closeModal('details-modal'); editBook(Number(arg)); },
    closeImportAndRefresh: () => { closeModal('import-modal'); refreshBooks(); },
};
const SUBMIT_ACTIONS = {
    saveBook, importSingleFile, importFolder, importCalibre,
    importFromURL, importFromOPDS, importFromISBN,
};
const CHANGE_ACTIONS = { applyFilters };

document.addEventListener('click', (event) => {
    const el = event.target.closest('[data-action]');
    if (!el) return;
    const action = CLICK_ACTIONS[el.dataset.action];
    if (action) action(el.dataset.arg, el, event);
});
document.addEventListener('submit', (event) => {
    const form = event.target.closest('form[data-submit]');
    const action = form && SUBMIT_ACTIONS[form.dataset.submit];
    if (action) action(event);
});
document.addEventListener('change', (event) => {
    const el = event.target.closest('[data-change]');
    const action = el && CHANGE_ACTIONS[el.dataset.change];
    if (action) action(event);
});
// Image load errors do not bubble, so listen in the capture phase.
document.addEventListener('error', (event) => {
    const img = event.target;
    if (!(img instanceof HTMLImageElement) || !img.dataset.onerror) return;
    if (img.dataset.onerror === 'hide') {
        img.style.display = 'none';
    } else if (img.dataset.onerror === 'cover-placeholder' && img.parentElement) {
        img.parentElement.innerHTML = '<div class="book-cover-placeholder">&#128214;</div>';
    }
}, true);
