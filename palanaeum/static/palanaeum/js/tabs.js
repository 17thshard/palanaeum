function showTab(tab_id, update_hash) {
    if (update_hash === undefined) {
        update_hash = true;
    }
    let tab_nav = $('#tab-nav');
    $('.tab').hide();
    $('#' + tab_id).show();
    tab_nav.find('a').removeClass('w3-theme-action');
    tab_nav.find('a[data-tab-name="' + tab_id + '"]').addClass('w3-theme-action');
    if (update_hash) {
        window.location.hash = tab_id;
    }
}
$(function(){
    const tab_nav = $('#tab-nav');
    const default_tab = tab_nav.find('a.w3-theme-action').data('tab-name');

    tab_nav.find('a').click(function(){
        let tab_name = $(this).data('tab-name');
        showTab(tab_name);
    });

    const tab_names = tab_nav.find('a').map(function () {
      return $(this).data('tab-name');
    }).get();

    function activateTabForHash(resetToDefault) {
        const hash = window.location.hash.substring(1);

        if (tab_names.indexOf(hash) !== -1) {
            showTab(hash, false);
        } else if (hash) {
            const target = document.getElementById(hash) || document.getElementsByName(hash)[0];
            if (target) {
                const tab_id = $(target).closest('.tab').attr('id');
                if (tab_id && tab_names.indexOf(tab_id) !== -1) {
                    showTab(tab_id, false);
                    target.scrollIntoView();
                }
            }
        } else if (resetToDefault && default_tab) {
            showTab(default_tab, false);
        }
    }

    activateTabForHash(false);
    $(window).on('hashchange', function(){
        activateTabForHash(true);
    });
});